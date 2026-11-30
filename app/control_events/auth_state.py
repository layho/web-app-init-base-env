"""Durable server registry for the isolated engine.

This file stores public principal records and the policy revision. Consumed
nonces are not authoritative here: they commit in the SQLite transaction
with the event or other write. A missing file is a new registry. A present
file that cannot be read as that registry fails closed. This module does
not derive a credential, verify a proof, or authorize a request.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from app.control_diagnostics.safe_io import open_root

from .atomic import atomic_write
from .auth_bind import POLICY_REVISION
from .errors import ControlError

_MAX_REGISTRY_BYTES = 4 * 1024 * 1024


def empty_state() -> dict:
    return {
        "policy": {"revision": POLICY_REVISION},
        "principals": {},
        "nonces": {},
        "revoked_signers": [],
    }


def _corrupt(exc: Exception | None = None) -> ControlError:
    error = ControlError("AUTH_STATE_CORRUPT", 503, "auth state is corrupt")
    if exc is not None:
        raise error from exc
    raise error


def load_state(path: Path) -> dict:
    """Load a registry. Absence is empty. Corruption does not become empty."""

    try:
        parent_fd = open_root(path.parent)
        try:
            return load_state_at(parent_fd, path.name)
        finally:
            os.close(parent_fd)
    except OSError as exc:
        _corrupt(exc)


def load_state_at(parent_fd: int, name: str) -> dict:
    """Load the same validated registry relative to a held directory."""
    if not isinstance(name, str) or not name or name in {".", ".."} or "/" in name:
        _corrupt()
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=parent_fd)
        except FileNotFoundError:
            return empty_state()
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o022
                    or info.st_size > _MAX_REGISTRY_BYTES):
                _corrupt()
            raw = handle.read(_MAX_REGISTRY_BYTES + 1)
            if len(raw) > _MAX_REGISTRY_BYTES:
                _corrupt()
            loaded = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        _corrupt(exc)
    if not isinstance(loaded, dict):
        _corrupt()
    policy = loaded.get("policy")
    principals = loaded.get("principals")
    nonces = loaded.get("nonces")
    revoked = loaded.get("revoked_signers")
    if not isinstance(policy, dict) or isinstance(policy.get("revision"), bool) or not isinstance(policy.get("revision"), int):
        _corrupt()
    if not isinstance(principals, dict) or not isinstance(nonces, dict) or not isinstance(revoked, list):
        _corrupt()
    if any(not isinstance(item, str) or item == "" for item in revoked):
        _corrupt()
    for principal_id, record in principals.items():
        if not isinstance(principal_id, str) or principal_id == "" or not isinstance(record, dict):
            _corrupt()
    for slot, row in nonces.items():
        if not isinstance(slot, str) or slot == "" or not isinstance(row, dict):
            _corrupt()
        expires = row.get("expires_at")
        principal = row.get("principal_id")
        if isinstance(expires, bool) or not isinstance(expires, int) or not isinstance(principal, str) or principal == "":
            _corrupt()
    return {
        "policy": {"revision": policy["revision"]},
        "principals": principals,
        "nonces": nonces,
        "revoked_signers": list(revoked),
    }


def save_state(path: Path, state: dict) -> None:
    atomic_write(path, json.dumps(state, sort_keys=True).encode())
