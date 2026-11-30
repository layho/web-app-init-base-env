"""Durable dispatch for one exact, already authorized Preview deployment."""

from contextlib import closing, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys

from deploy.hostops.preview_preflight import observe_preview


class PreviewBusy(RuntimeError):
    pass


class PreviewTransaction:
    def __init__(self, state_dir: Path, authority, service, *, clock):
        self.directory = state_dir
        self.authority = authority
        self.service = service
        self.clock = clock

    @contextmanager
    def _locked(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Expected a private Preview transaction directory")
        fd = os.open(self.directory / "deploy.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError("Expected a private Preview transaction lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise PreviewBusy("Preview transaction is already executing") from error
            path = self.directory / "deploy.sqlite3"
            database = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(database)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    raise ValueError("Expected a private Preview transaction database")
            finally:
                os.close(database)
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS deploy (operation TEXT PRIMARY KEY, "
                    "binding TEXT NOT NULL, expected TEXT NOT NULL, previous TEXT NOT NULL, "
                    "state TEXT NOT NULL)"
                )
                yield db
        finally:
            os.close(fd)

    @staticmethod
    def _healthy(observation, sha):
        return observation.service_active and observation.listener_healthy and observation.running_sha == sha

    def deploy(self, *, run, run_id, token, generation, candidate):
        target = self.authority.target
        binding = json.dumps(
            [asdict(target), asdict(candidate), self.authority.principal.principal_id, run_id, generation],
            sort_keys=True, separators=(",", ":"),
        )
        operation = hashlib.sha256(binding.encode()).hexdigest()
        with self._locked() as db:
            self.authority.verify(
                run=run, run_id=run_id, token=token, generation=generation, now=self.clock(),
                candidate=candidate, operation="deploy.switch",
                host_id=target.host_id, service_id=target.service_id,
            )
            row = db.execute("SELECT state FROM deploy WHERE operation=?", (operation,)).fetchone()
            if row:
                return row[0]
            existing = db.execute("SELECT 1 FROM deploy WHERE state IN ('DISPATCHED', 'UNKNOWN')").fetchone()
            if existing:
                raise PreviewBusy("An earlier Preview deployment requires reconciliation")
            before = self.service.observe()
            if not before.running_sha or not self._healthy(before, before.running_sha):
                raise ValueError("Preview baseline is not healthy")
            expected = candidate.merge
            if self._healthy(before, expected) and self.service.checkout_sha() == expected:
                with db:
                    db.execute("INSERT INTO deploy VALUES (?, ?, ?, ?, ?)",
                               (operation, binding, expected, before.running_sha, "UNCHANGED"))
                return "UNCHANGED"
            if before.running_sha != candidate.base or self.service.checkout_sha() != candidate.base:
                raise ValueError("Preview baseline differs from the authorized base")
            with db:
                db.execute("INSERT INTO deploy VALUES (?, ?, ?, ?, ?)",
                           (operation, binding, expected, before.running_sha, "DISPATCHED"))
            success = self.service.update(expected)
            after = self.service.observe()
            if success and self._healthy(after, expected) and self.service.checkout_sha() == expected:
                state = "COMMITTED"
            elif not success and self._healthy(after, before.running_sha):
                # The updater must also prove the checkout was restored before
                # this is promoted to a durable rollback result.
                state = "ROLLED_BACK" if self.service.checkout_sha() == before.running_sha else "UNKNOWN"
            else:
                state = "UNKNOWN"
            with db:
                db.execute("UPDATE deploy SET state=? WHERE operation=?", (state, operation))
            return state

    def unresolved(self):
        """Read durable interrupted attempts. Never replay a service mutation."""
        with self._locked() as db:
            return db.execute(
                "SELECT operation, expected, previous, state FROM deploy "
                "WHERE state IN ('DISPATCHED', 'UNKNOWN') ORDER BY operation"
            ).fetchall()


class MacOSPreviewService:
    def __init__(self):
        self.root = Path.home() / "web-app-init-base-env-preview"

    def observe(self):
        return observe_preview(self.root)

    def checkout_sha(self):
        result = subprocess.run(
            ["/usr/bin/git", "rev-parse", "--verify", "HEAD"], cwd=self.root,
            capture_output=True, text=True, check=True, timeout=5,
        )
        return result.stdout.strip()

    def update(self, sha):
        if sys.platform != "darwin" or self.root.is_symlink():
            raise ValueError("A dedicated macOS Preview checkout is required")
        script = self.root / "deploy/macmini/manage.sh"
        if script.is_symlink() or script.resolve() != script:
            raise ValueError("Unsafe Preview updater path")
        result = subprocess.run(
            ["/bin/bash", str(script), "update-preview-exact", sha],
            cwd=self.root, stdin=subprocess.DEVNULL,
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "APP_INIT_SYSTEM_SERVICE": "1"},
        )
        return result.returncode == 0
