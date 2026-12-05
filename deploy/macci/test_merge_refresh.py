"""Exact merge refresh: stable commit, conflict is not an ancestor success."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import merge_refresh as refresh


def git(folder, *args):
    return subprocess.check_output(["git", "-C", folder, *args], text=True).strip()


class MergeRefreshTests(unittest.TestCase):
    def setUp(self):
        refresh.clear_cache()

    def pair(self, conflict):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = tmp.name
        subprocess.check_call(["git", "init", "-q", "-b", "main", folder])
        subprocess.check_call(["git", "-C", folder, "config", "user.email", "t@example.invalid"])
        subprocess.check_call(["git", "-C", folder, "config", "user.name", "t"])
        path = Path(folder) / "base.txt"
        path.write_text("base\n")
        subprocess.check_call(["git", "-C", folder, "add", "base.txt"])
        subprocess.check_call(["git", "-C", folder, "commit", "-qm", "base"])
        if conflict:
            subprocess.check_call(["git", "-C", folder, "checkout", "-q", "-b", "side"])
            path.write_text("side\n")
            subprocess.check_call(["git", "-C", folder, "commit", "-qam", "side"])
            head = git(folder, "rev-parse", "HEAD")
            subprocess.check_call(["git", "-C", folder, "checkout", "-q", "main"])
            path.write_text("other\n")
            subprocess.check_call(["git", "-C", folder, "commit", "-qam", "other"])
            base = git(folder, "rev-parse", "HEAD")
            return folder, base, head
        subprocess.check_call(["git", "-C", folder, "checkout", "-q", "-b", "side"])
        (Path(folder) / "side.txt").write_text("side\n")
        subprocess.check_call(["git", "-C", folder, "add", "side.txt"])
        subprocess.check_call(["git", "-C", folder, "commit", "-qm", "side"])
        head = git(folder, "rev-parse", "HEAD")
        subprocess.check_call(["git", "-C", folder, "checkout", "-q", "main"])
        base = git(folder, "rev-parse", "HEAD")
        return folder, base, head

    def test_clean_merge_is_stable_and_names_both_parents(self):
        folder, base, head = self.pair(False)
        first = refresh.deterministic_merge(folder, base, head)
        second = refresh.deterministic_merge(folder, base, head)
        self.assertEqual(first, second)
        self.assertNotIn(first, {None, base, head})
        self.assertEqual(git(folder, "rev-parse", first + "^1", first + "^2").split(), [base, head])

    def test_conflict_returns_none_instead_of_an_ancestor(self):
        folder, base, head = self.pair(True)
        self.assertIsNone(refresh.deterministic_merge(folder, base, head))
        self.assertNotEqual(base, head)

    def test_cache_is_the_pair_plus_ttl_not_the_head_alone(self):
        calls = []

        def build():
            calls.append("same")
            return "a" * 40

        self.assertEqual(refresh.cached_merge("repo", "b" * 40, "c" * 40, build), "a" * 40)
        self.assertEqual(refresh.cached_merge("repo", "b" * 40, "c" * 40, build), "a" * 40)
        self.assertEqual(calls, ["same"])
        self.assertIsNone(refresh.cached_merge("repo", "d" * 40, "c" * 40, lambda: None))
        refresh._CACHE[("repo", "b" * 40, "c" * 40)] = (refresh.time.monotonic() - refresh.TTL - 1, "a" * 40)
        self.assertEqual(refresh.cached_merge("repo", "b" * 40, "c" * 40, build), "a" * 40)
        self.assertEqual(calls, ["same", "same"])
