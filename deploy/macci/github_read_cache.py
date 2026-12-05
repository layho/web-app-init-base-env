"""Short-lived GitHub GET cache for MacCI.

Entries expire by time even when the URL still names the same commit. After
the TTL, the caller revalidates with ETag. Status and check-run URLs are not
served from the TTL: a receipt can appear without the commit changing.
"""
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

TTL = 30
MAX_ROWS = 64
MAX_BODY = 1024 * 1024
ETAG = re.compile(r'(?:W/)?"[^"\r\n]{1,255}"')


def _key(url, token):
    return hashlib.sha256((url + "\n" + token).encode()).hexdigest()


def _usable(root):
    try:
        info = Path(root).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077


class GitHubGetCache:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "github-get-cache.sqlite3"

    def _connect(self):
        if not _usable(self.root):
            return None
        db = sqlite3.connect(self.path, timeout=2)
        os.chmod(self.path, 0o600)
        db.execute("""CREATE TABLE IF NOT EXISTS gets (
                   key TEXT PRIMARY KEY, etag TEXT, checked INTEGER NOT NULL, body BLOB NOT NULL)""")
        return db

    def lookup(self, url, token):
        db = self._connect()
        if db is None:
            return None
        try:
            row = db.execute("SELECT etag,checked,body FROM gets WHERE key=?", (_key(url, token),)).fetchone()
        finally:
            db.close()
        if row is None:
            return None
        etag, checked, body = row
        fresh = isinstance(checked, int) and 0 <= int(time.time()) - checked < TTL
        try:
            payload = json.loads(body)
        except (UnicodeError, ValueError):
            return None
        return {"etag": etag, "fresh": fresh, "payload": payload}

    def store(self, url, token, body, etag):
        if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_BODY:
            return
        if etag is not None and not ETAG.fullmatch(etag):
            etag = None
        try:
            payload = json.loads(body)
        except (UnicodeError, ValueError):
            return
        db = self._connect()
        if db is None:
            return
        try:
            db.execute("INSERT OR REPLACE INTO gets VALUES (?,?,?,?)",
                       (_key(url, token), etag, int(time.time()), body))
            db.execute("DELETE FROM gets WHERE key IN (SELECT key FROM gets ORDER BY checked DESC LIMIT -1 OFFSET ?)",
                       (MAX_ROWS,))
            db.commit()
        finally:
            db.close()
        return payload

    def touch(self, url, token):
        db = self._connect()
        if db is None:
            return
        try:
            db.execute("UPDATE gets SET checked=? WHERE key=?", (int(time.time()), _key(url, token)))
            db.commit()
        finally:
            db.close()


def allows_ttl(url):
    """Receipts change without the commit id changing, so they stay live."""
    return "/statuses" not in url and "check-runs" not in url


def consume(response, cache, url, token):
    code = getattr(response, "status", None)
    if code is None:
        code = response.getcode()
    if code == 304:
        cache.touch(url, token)
        hit = cache.lookup(url, token)
        if hit is None:
            raise RuntimeError("GitHub cache revalidation missed its saved body")
        return hit["payload"]
    raw = response.read()
    payload = json.loads(raw)
    cache.store(url, token, raw, response.headers.get("ETag"))
    return payload
