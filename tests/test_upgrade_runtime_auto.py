"""Offline safety tests: opted-in MacCI scheduler runtime refresh."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(SOURCE))
import upgrade_runtime_auto as auto
sys.path.remove(str(SOURCE))
A, B = "a" * 40, "b" * 40


class RuntimeAutoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name) / "scheduler"
        root.mkdir(mode=0o700)
        for key, value in (("ROOT", root),):
            p = patch.object(auto.scheduler, key, value)
            p.start()
            self.addCleanup(p.stop)
        for path_attr, path in (
            ("OPT_IN", root / "runtime-auto-update.enabled"),
            ("INSTALLED", root / "runtime-installed-sha"),
        ):
            p = patch.object(auto, path_attr, path)
            p.start()
            self.addCleanup(p.stop)

    def enable(self, installed=A):
        auto.OPT_IN.write_text("enabled\n")
        auto.OPT_IN.chmod(0o600)
        if installed is not None:
            auto.INSTALLED.write_text(installed + "\n")
            auto.INSTALLED.chmod(0o600)

    def test_disabled_never_queries_remote_or_changes_host(self):
        with patch.object(auto.upgrade, "remote_ref") as remote, \
             patch.object(auto, "candidate_accepted") as accepted, \
             patch.object(auto.subprocess, "run") as run:
            self.assertEqual(auto.run_once(), "disabled")
            remote.assert_not_called()
            accepted.assert_not_called()
            run.assert_not_called()

    def test_up_to_date_no_clone(self):
        self.enable()
        with patch.object(auto.upgrade, "remote_ref", return_value=A), \
             patch.object(auto, "candidate_accepted") as accepted:
            self.assertEqual(auto.run_once(), "current")
            accepted.assert_not_called()

    def test_installed_main_still_takes_a_newer_tested_preview(self):
        self.enable()
        preview = "c" * 40
        refs = iter([A, preview, preview])
        invokes = []

        def command(args, **kwargs):
            invokes.append(args)
            if args[0] == "git" and "clone" in args:
                root = Path(args[-1])
                (root / "deploy/app-init").mkdir(parents=True)
                (root / "deploy/app-init/install-upgrade-scheduler.py").write_text("# reviewed")
            return None

        with patch.object(auto.upgrade, "remote_ref", side_effect=lambda *_: next(refs)), \
             patch.object(auto, "candidate_accepted") as accepted, \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=True), \
             patch.object(auto.upgrade, "line", side_effect=[preview, ""]), \
             patch.object(auto.subprocess, "run", side_effect=command):
            self.assertEqual(auto.run_once(), "preview_upgraded")
        accepted.assert_not_called()
        self.assertEqual(invokes[1][invokes[1].index("--sha") + 1], preview)
        self.assertEqual(invokes[1][invokes[1].index("--source-ref") + 1], "preview")

    def test_installed_main_skips_an_untested_preview(self):
        self.enable()
        preview = "c" * 40

        def refs(_url, ref):
            return A if ref.endswith("/main") else preview

        with patch.object(auto.upgrade, "remote_ref", side_effect=refs), \
             patch.object(auto, "candidate_accepted") as accepted, \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=False), \
             patch.object(auto.subprocess, "run") as run:
            self.assertEqual(auto.run_once(), "current")
        accepted.assert_not_called()
        run.assert_not_called()

    def test_installed_main_skips_a_preview_that_does_not_contain_it(self):
        self.enable()
        preview = "c" * 40

        def refs(_url, ref):
            return A if ref.endswith("/main") else preview

        with patch.object(auto.upgrade, "remote_ref", side_effect=refs), \
             patch.object(auto, "candidate_accepted") as accepted, \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=False), \
             patch.object(auto.subprocess, "run") as run:
            self.assertEqual(auto.run_once(), "current")
        accepted.assert_not_called()
        run.assert_not_called()

    def test_tested_preview_stays_when_older_main_is_still_accepted(self):
        self.enable()
        preview = "c" * 40
        calls = {"n": 0}

        def command(args, **kwargs):
            calls["n"] += 1
            if args[0] == "git" and "clone" in args:
                root = Path(args[-1])
                (root / "deploy/app-init").mkdir(parents=True)
                (root / "deploy/app-init/install-upgrade-scheduler.py").write_text("# reviewed")
            return None

        def refs(_url, ref):
            return A if ref.endswith("/main") else preview

        with patch.object(auto.upgrade, "remote_ref", side_effect=refs), \
             patch.object(auto, "candidate_accepted", return_value=True) as accepted, \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=True), \
             patch.object(auto.upgrade, "line", side_effect=[preview, ""]), \
             patch.object(auto.subprocess, "run", side_effect=command):
            self.assertEqual(auto.run_once(), "preview_upgraded")
            auto.INSTALLED.write_text(preview + "\n")
            auto.INSTALLED.chmod(0o600)
            self.assertEqual(auto.run_once(), "current")
        self.assertEqual(accepted.call_count, 1)
        self.assertEqual(calls["n"], 2)

    def test_is_ancestor_follows_merge_base(self):
        work = Path(self.temp.name) / "commits"
        work.mkdir()

        def git(*args):
            auto.subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)

        git("init", "--quiet")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        (work / "f").write_text("a\n")
        git("add", "f")
        git("commit", "-m", "a", "--quiet")
        parent = auto.subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True,
        ).stdout.decode().strip()
        (work / "f").write_text("b\n")
        git("commit", "-am", "b", "--quiet")
        child = auto.subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True,
        ).stdout.decode().strip()
        with patch.object(auto, "OFFICIAL", str(work)):
            self.assertTrue(auto._is_ancestor(parent, child))
            self.assertFalse(auto._is_ancestor(child, parent))
            self.assertTrue(auto._is_ancestor(parent, parent))
            with self.assertRaisesRegex(ValueError, "ancestry unavailable"):
                auto._is_ancestor(parent, "d" * 40)

    def test_missing_acceptance_never_executes_source(self):
        self.enable()
        with patch.object(auto.upgrade, "remote_ref", return_value=B), \
             patch.object(auto, "candidate_accepted", return_value=False), \
             patch.object(auto.subprocess, "run") as run:
            self.assertEqual(auto.run_once(), "unaccepted")
            run.assert_not_called()

    def test_invalid_controls_or_untrusted_main_fail_closed(self):
        self.enable()
        auto.INSTALLED.write_text("not-a-sha")
        with self.assertRaisesRegex(ValueError, "Invalid installed"):
            auto.run_once()
        auto.INSTALLED.write_text(A)
        auto.OPT_IN.unlink()
        auto.OPT_IN.symlink_to(auto.INSTALLED)
        with self.assertRaisesRegex(ValueError, "Unsafe runtime"):
            auto.run_once()
        auto.OPT_IN.unlink()
        self.enable()
        with patch.object(auto.upgrade, "remote_ref", return_value="untrusted"):
            with self.assertRaisesRegex(ValueError, "No exact"):
                auto.run_once()

    def test_exact_accepted_main_must_be_checked_out_before_install(self):
        self.enable()
        git_refs = iter([B, B])
        invokes = []
        def command(args, **kwargs):
            invokes.append(args)
            if args[0] == "git" and "clone" in args:
                self.assertIn("http.version=HTTP/1.1", args)
                if kwargs["env"].get("APP_FORGE_PROVIDER") == "gitea":
                    self.assertIn("Authorization: token ", kwargs["env"].get("GIT_CONFIG_VALUE_0", ""))
                else:
                    self.assertIn("ProxyCommand=", kwargs["env"]["GIT_SSH_COMMAND"])
                # The temp checkout belongs only to the verified test.
                root = Path(args[-1])
                (root / "deploy/app-init").mkdir(parents=True)
                (root / "deploy/app-init/install-upgrade-scheduler.py").write_text("# reviewed")
            return None
        with patch.object(auto.upgrade, "remote_ref", side_effect=lambda *_: next(git_refs)), \
             patch.object(auto, "candidate_accepted", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=False), \
             patch.object(auto.upgrade, "line", side_effect=[B, ""]), \
             patch.object(auto.subprocess, "run", side_effect=command):
            self.assertEqual(auto.run_once(), "upgraded")
        self.assertEqual(len(invokes), 2)
        self.assertEqual(invokes[0][:6], ["git", "-c", "http.proxy=" + auto.upgrade.github_proxy(),
                                         "-c", "http.version=HTTP/1.1", "clone"])
        self.assertNotIn("--no-checkout", invokes[0])
        self.assertIn("--apply", invokes[1])
        self.assertIn("--upgrade", invokes[1])
        self.assertEqual(invokes[1][invokes[1].index("--sha") + 1], B)
        self.assertEqual(invokes[1][invokes[1].index("--check-repo") + 1], auto.PANEL)

    def test_checkout_sha_mismatch_never_runs_installer(self):
        self.enable()
        invoked = []
        def clone(args, **kwargs):
            invoked.append(args)
        with patch.object(auto.upgrade, "remote_ref", return_value=B), \
             patch.object(auto, "candidate_accepted", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=False), \
             patch.object(auto.upgrade, "line", return_value=A), \
             patch.object(auto.subprocess, "run", side_effect=clone):
            with self.assertRaisesRegex(ValueError, "advanced"):
                auto.run_once()
        self.assertEqual(len(invoked), 1)

    def test_acceptance_must_match_closed_owner_issue_and_exact_sha(self):
        issue = {
            "title": "[BASE-ACCEPTANCE " + B + "]", "state": "closed",
            "user": {"login": "layho"}, "closed_by": {"login": "layho"},
            "body": '[BASE_ACCEPTANCE] ' + json.dumps({
                "schema": 1, "candidate_sha": B, "tested_merge": B,
                "expected_main_sha": A, "test_head": A, "tree": A
            })
        }
        class Response:
            def __init__(self, data): self.data = data
            def __enter__(self): return self
            def __exit__(self, *args): return False
        def run_issue(data):
            class Opener:
                def open(self, req, timeout):
                    return Response(data)
            with patch.object(auto.upgrade, "read_token", return_value="test-token"), \
                 patch.object(auto, "build_opener", return_value=Opener()), \
                 patch.object(auto.json, "load", side_effect=lambda _: data):
                return auto.candidate_accepted(B)
        self.assertTrue(run_issue([issue]))
        self.assertFalse(run_issue([{**issue, "closed_by": {"login": "other"}}]))
        self.assertFalse(run_issue([{**issue, "title": "other"}]))
        self.assertFalse(run_issue([{**issue, "body": "[BASE_ACCEPTANCE] {}"}]))

    def test_gitea_acceptance_is_complete_and_stays_layho(self):
        body = "[BASE_ACCEPTANCE] " + json.dumps({
            "schema": 1, "candidate_sha": B, "tested_merge": B,
            "expected_main_sha": A, "test_head": A, "tree": A,
        })
        layho = {"id": 1, "title": "[BASE-ACCEPTANCE " + B + "]", "state": "closed",
                 "user": {"login": "layho"}, "pull_request": None, "body": body}
        service = {**layho, "id": 2, "user": {"login": "basepreview-web"}}

        class Response:
            def __init__(self, rows, total):
                self.rows = rows
                self.headers = {"X-Total-Count": str(total)}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def run(rows, total):
            class Opener:
                def open(self, req, timeout):
                    page = int(req.full_url.rsplit("page=", 1)[-1])
                    if page == 1:
                        return Response(rows, total)
                    return Response([], total)
            with patch.object(auto.upgrade, "is_gitea", return_value=True), \
                 patch.object(auto.upgrade, "read_token", return_value="test-token"), \
                 patch.object(auto, "build_opener", return_value=Opener()), \
                 patch.object(auto.json, "load", side_effect=lambda response: response.rows):
                return auto.candidate_accepted(B)

        self.assertTrue(run([layho], 1))
        self.assertFalse(run([service], 1))

        filler = {"title": "other", "state": "closed", "user": {"login": "layho"},
                  "closed_by": {"login": "layho"}, "body": ""}

        class GithubResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class GithubOpener:
            def open(self, req, timeout):
                return GithubResponse()

        full_pages = {"n": 0}

        def full(_response):
            full_pages["n"] += 1
            return [filler] * 100

        with patch.object(auto.upgrade, "is_gitea", return_value=False), \
             patch.object(auto.upgrade, "read_token", return_value="test-token"), \
             patch.object(auto, "build_opener", return_value=GithubOpener()), \
             patch.object(auto.json, "load", side_effect=full):
            with self.assertRaisesRegex(ValueError, "acceptance issue"):
                auto.candidate_accepted(B)
        self.assertEqual(full_pages["n"], 10)

        short_pages = {"n": 0}

        def short(_response):
            short_pages["n"] += 1
            return [filler] * (100 if short_pages["n"] == 1 else 1)

        with patch.object(auto.upgrade, "is_gitea", return_value=False), \
             patch.object(auto.upgrade, "read_token", return_value="test-token"), \
             patch.object(auto, "build_opener", return_value=GithubOpener()), \
             patch.object(auto.json, "load", side_effect=short):
            self.assertFalse(auto.candidate_accepted(B))
        self.assertEqual(short_pages["n"], 2)
        with self.assertRaisesRegex(ValueError, "acceptance issue"):
            run([layho], 80)
        with patch.object(auto.upgrade, "is_gitea", return_value=True), \
             patch.object(auto.upgrade, "read_token", return_value="test-token"), \
             patch.object(auto.upgrade, "complete_pages", return_value=None):
            with self.assertRaisesRegex(ValueError, "acceptance issue"):
                auto.candidate_accepted(B)
        self.enable()
        with patch.object(auto.upgrade, "remote_ref", return_value=B), \
             patch.object(auto, "candidate_accepted", side_effect=ValueError("Invalid acceptance issue listing")), \
             patch.object(auto.subprocess, "run") as run_install:
            with self.assertRaisesRegex(ValueError, "acceptance issue"):
                auto.run_once()
            run_install.assert_not_called()

    def test_preview_without_receipt_never_executes_source(self):
        self.enable()
        preview = "c" * 40

        def refs(_url, ref):
            return B if ref.endswith("/main") else preview

        with patch.object(auto.upgrade, "remote_ref", side_effect=refs), \
             patch.object(auto, "candidate_accepted", return_value=False), \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=False) as allowed, \
             patch.object(auto.subprocess, "run") as run:
            self.assertEqual(auto.run_once(), "unaccepted")
            allowed.assert_called_once_with(preview)
            run.assert_not_called()

    def test_tested_preview_installs_without_publishing_main(self):
        self.enable()
        preview = "c" * 40
        refs = iter([B, preview, preview])
        invokes = []

        def command(args, **kwargs):
            invokes.append(args)
            if args[0] == "git" and "clone" in args:
                self.assertIn("--branch", args)
                self.assertEqual(args[args.index("--branch") + 1], "preview")
                root = Path(args[-1])
                (root / "deploy/app-init").mkdir(parents=True)
                (root / "deploy/app-init/install-upgrade-scheduler.py").write_text("# reviewed")
            return None

        with patch.object(auto.upgrade, "remote_ref", side_effect=lambda *_: next(refs)), \
             patch.object(auto, "candidate_accepted", return_value=False), \
             patch.object(auto.upgrade, "preview_tip_authorized", return_value=True), \
             patch.object(auto, "_is_ancestor", return_value=True), \
             patch.object(auto.upgrade, "line", side_effect=[preview, ""]), \
             patch.object(auto.subprocess, "run", side_effect=command):
            self.assertEqual(auto.run_once(), "preview_upgraded")
        self.assertEqual(invokes[1][invokes[1].index("--sha") + 1], preview)
        self.assertEqual(invokes[1][invokes[1].index("--source-ref") + 1], "preview")
        self.assertIn("--upgrade", invokes[1])
        self.assertNotIn("--source-ref", invokes[0])


if __name__ == "__main__":
    unittest.main()
