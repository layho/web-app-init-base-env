"""Durable dispatch for one exact, already authorized Preview deployment."""

from contextlib import closing, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys

from app.control_authz.canonical import candidate_id_for
from app.control_identity.lease import LEASE_TTL, new_token, phase_subject, token_hash
from deploy.hostops.preview_preflight import observe_preview


class PreviewBusy(RuntimeError):
    pass


class PreviewTransaction:
    def __init__(self, state_dir: Path, authority, service, *, clock, approval_resolver=None):
        self.directory = state_dir
        self.authority = authority
        self.service = service
        self.clock = clock
        self._approval_resolver = approval_resolver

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
                db.execute(
                    "CREATE TABLE IF NOT EXISTS lease (generation INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "approval TEXT UNIQUE NOT NULL, record TEXT NOT NULL)"
                )
                yield db
        finally:
            os.close(fd)

    @staticmethod
    def _healthy(observation, sha):
        return observation.service_active and observation.listener_healthy and observation.running_sha == sha

    def issue(self, candidate, operation_id=None):
        """Issue a one-use lease from the configured server approval authority."""
        if self._approval_resolver is None:
            raise PermissionError("Preview approval authority is unavailable")
        target = self.authority.target
        principal = self.authority.principal
        if candidate.candidate_id != candidate_id_for(
            target.repo_id, candidate.task_id, candidate.head, candidate.base,
            candidate.merge, candidate.tree,
        ):
            raise ValueError("Candidate identity does not match")
        with self._locked() as db, db:
            now = self.clock()
            approval = self._approval_resolver(target, principal, candidate, now)
            if not isinstance(approval, str) or not approval:
                raise PermissionError("Trusted Preview approval is required")
            if db.execute("SELECT 1 FROM lease WHERE approval=?", (approval,)).fetchone():
                raise PreviewBusy("Preview approval has already issued a lease")
            if operation_id is not None:
                if not isinstance(operation_id, str) or re.fullmatch(r"[0-9a-f]{32}", operation_id) is None:
                    raise ValueError("Preview retry operation is invalid")
                for (record,) in db.execute("SELECT record FROM lease"):
                    try:
                        stored = json.loads(record)
                    except ValueError:
                        continue
                    if isinstance(stored, dict) and stored.get("operation_id") == operation_id:
                        raise PreviewBusy("Preview retry operation was already consumed")
            if db.execute("SELECT 1 FROM deploy WHERE state IN ('DISPATCHED', 'UNKNOWN')").fetchone():
                raise PreviewBusy("Preview deployment requires reconciliation")
            # There can only be one outstanding lease for this fixed host service.
            if any(json.loads(record)["expires_at"] > now
                   for (record,) in db.execute("SELECT record FROM lease ORDER BY generation DESC LIMIT 1")):
                raise PreviewBusy("Preview lease is already active")
            token = new_token()
            run_id = "run_" + secrets.token_hex(16)
            cursor = db.execute("INSERT INTO lease (approval, record) VALUES (?, '{}')", (approval,))
            generation = cursor.lastrowid
            run = {
                **asdict(candidate), "run_id": run_id, "state": "RUNNING",
                "scope": target.repo_id, "operation_scope": "deploy.switch",
                "principal_id": principal.principal_id, "generation": generation,
                "token_hash": token_hash(token), "expires_at": now + LEASE_TTL,
                "app_id": target.app_id, "producer_id": principal.producer_id,
                "stream_id": principal.stream_id, "phase": "deploy",
                "subject": phase_subject("deploy", candidate.task_id, candidate.candidate_id),
            }
            if operation_id is not None:
                run["operation_id"] = operation_id
            self.authority.verify(
                run=run, run_id=run_id, token=token, generation=generation, now=now,
                candidate=candidate, operation="deploy.switch",
                host_id=target.host_id, service_id=target.service_id,
            )
            db.execute("UPDATE lease SET record=? WHERE generation=?", (json.dumps(run), generation))
            return run_id, token, generation

    def execute(self, *, run_id, token, generation, candidate):
        """Server entry: resolve the run from durable state, never from a request."""
        self.recover()
        return self._deploy(run_id=run_id, token=token, generation=generation, candidate=candidate)

    def recover(self):
        """Reconcile a completed child without replaying an interrupted effect."""
        with self._locked() as db, db:
            pending = db.execute(
                "SELECT operation, expected, previous FROM deploy "
                "WHERE state IN ('DISPATCHED', 'UNKNOWN')"
            ).fetchall()
            if not pending or not self.service.quiescent():
                return []
            after = self.service.observe()
            checkout = self.service.checkout_sha()
            if not self.service.quiescent():
                return []
            completed = []
            for operation, expected, previous in pending:
                if checkout == expected and self._healthy(after, expected):
                    state = "COMMITTED"
                elif checkout == previous and self._healthy(after, previous):
                    state = "RESTORED"
                else:
                    continue
                db.execute("UPDATE deploy SET state=? WHERE operation=?", (state, operation))
                completed.append((operation, state))
            return completed

    def _deploy(self, *, run_id, token, generation, candidate):
        target = self.authority.target
        binding = json.dumps(
            [asdict(target), asdict(candidate), self.authority.principal.principal_id, run_id, generation],
            sort_keys=True, separators=(",", ":"),
        )
        operation = hashlib.sha256(binding.encode()).hexdigest()
        with self._locked() as db:
            lease = db.execute(
                "SELECT approval, record FROM lease WHERE generation=?", (generation,)
            ).fetchone()
            if lease is None or self._approval_resolver is None:
                raise PermissionError("Preview lease does not exist")
            approval, record = lease
            run = json.loads(record)
            now = self.clock()
            if self._approval_resolver(target, self.authority.principal, candidate, now) != approval:
                raise PermissionError("Preview approval was revoked or changed")
            self.authority.verify(
                run=run, run_id=run_id, token=token, generation=generation, now=now,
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
            # Health and checkout probes may outlast the approval or lease.
            now = self.clock()
            if (now >= run["expires_at"] or
                    self._approval_resolver(target, self.authority.principal, candidate, now) != approval):
                raise PermissionError("Preview approval or lease expired before dispatch")
            with db:
                db.execute("INSERT INTO deploy VALUES (?, ?, ?, ?, ?)",
                           (operation, binding, expected, before.running_sha, "DISPATCHED"))
            success = self.service.update(expected, token)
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


class PreviewUpdater:
    def __init__(self, *, fault=None):
        self.fault = fault
        self.root = Path.home() / "web-app-init-base-env-preview"

    def observe(self):
        return observe_preview(self.root)

    def quiescent(self):
        return not os.path.lexists(self.root / ".webapp-deploy.lock")

    def checkout_sha(self):
        result = subprocess.run(
            ["/usr/bin/git", "rev-parse", "--verify", "HEAD"], cwd=self.root,
            capture_output=True, text=True, check=True, timeout=5,
        )
        return result.stdout.strip()

    def update(self, sha, dispatch):
        if sys.platform != self.platform or self.root.is_symlink():
            raise ValueError("A dedicated Preview checkout is required")
        if not isinstance(dispatch, str) or not dispatch:
            raise ValueError("Preview dispatch token is required")
        from deploy.hostops.retry_install import InstallRefused, verified_updater
        try:
            bound = verified_updater(self.root)
        except InstallRefused as error:
            if error.reason == "not-enabled":
                raise ValueError("Preview retry updater is not enabled") from error
            raise ValueError("Preview updater artifact does not match the enabled generation") from error
        script = bound["script"]
        if script.is_symlink() or script.resolve() != script:
            raise ValueError("Unsafe Preview updater path")
        try:
            script.resolve().relative_to(self.root.resolve())
        except ValueError:
            pass
        else:
            raise ValueError("Preview updater code must stay outside the checkout")
        command = ["/bin/bash", str(script), "update-preview-exact", sha]
        if self.fault == "reject_healthy_switch":
            command.append("--reject-healthy-switch")
        # The token is given only to this child. A sibling update does not inherit it.
        result = subprocess.run(
            command,
            cwd=script.parents[2], stdin=subprocess.DEVNULL,
            env={
                "HOME": str(Path.home()), "PATH": "/usr/bin:/bin",
                "APP_INIT_SYSTEM_SERVICE": "1", "PREVIEW_RETRY_DISPATCH": dispatch,
                "PREVIEW_RUNTIME": str(self.root.resolve()),
                "PREVIEW_CODE": str(bound["source"]),
            },
        )
        return result.returncode == 0


class MacOSPreviewService(PreviewUpdater):
    platform = "darwin"


class LinuxPreviewService(PreviewUpdater):
    platform = "linux"
