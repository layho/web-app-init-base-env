"""GitHub GET cache expires by time and does not hide a new receipt."""
import os
import sqlite3
import tempfile
import unittest

import github_read_cache as cache


class GitHubReadCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.chmod(self.tmp.name, 0o700)
        self.cache = cache.GitHubGetCache(self.tmp.name)
        self.url = "https://api.github.com/repos/layho/web-app-init-base-env/issues/7/comments"
        self.token = "token-a"

    def test_same_url_expires_and_another_token_misses(self):
        self.cache.store(self.url, self.token, b'[{"id": 1}]', '"v1"')
        hit = self.cache.lookup(self.url, self.token)
        self.assertTrue(hit["fresh"])
        self.assertEqual(hit["payload"], [{"id": 1}])
        self.assertEqual(hit["etag"], '"v1"')
        self.assertIsNone(self.cache.lookup(self.url, "token-b"))
        with sqlite3.connect(self.cache.path) as db:
            db.execute("UPDATE gets SET checked=? ", (0,))
        stale = self.cache.lookup(self.url, self.token)
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["etag"], '"v1"')

    def test_status_urls_are_not_served_as_fresh_ttl(self):
        self.assertTrue(cache.allows_ttl(self.url))
        self.assertFalse(cache.allows_ttl(self.url.replace("/issues/7/comments", "/commits/" + "a" * 40 + "/statuses")))
        self.assertFalse(cache.allows_ttl("https://api.github.com/repos/x/y/commits/abc/check-runs"))
