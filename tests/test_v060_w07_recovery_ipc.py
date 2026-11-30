"""Recovery transport tests use only local sockets and a private Git fixture."""
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
import fcntl
import os
import socket
import sys
import time
from unittest.mock import Mock

import pytest

from deploy.hostops.preview_recovery_broker import admit_recovery
from deploy.hostops import preview_recovery_witness as witness
from deploy.macci import preview_recovery_ipc as ipc
from deploy.macci import merge_preview as coordinator
from deploy.macci.preview_journal import PreviewJournal

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="verified Linux kernel peer identity")

H, B, M, R = (c * 40 for c in "abcd")
REQUEST = ipc.RecoveryRequest("preview-local", "a" * 64, 227, H, B, M, R)


def test_broker_rejects_wrong_uid_before_authorization():
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with client, server:
        fence = Mock()
        authorized = Mock()
        with pytest.raises(PermissionError, match="requester"):
            ipc.grant_fence(server, coordinator_uid=os.getuid() + 1, fence=fence, authorize=authorized)
        fence.assert_not_called()
        authorized.assert_not_called()


def test_same_kernel_open_file_description_survives_grant(tmp_path, monkeypatch):
    path = tmp_path / "lock"
    path.touch(mode=0o600)
    real_stat = ipc.os.fstat

    def reviewed_fixture_stat(fd):
        info = real_stat(fd)
        class OwnerView:
            st_uid = 0

            def __getattr__(self, name):
                return getattr(info, name)

        return OwnerView()

    # Real socket, SCM_RIGHTS and flock. The temp fixture is user-owned.
    monkeypatch.setattr(ipc.os, "fstat", reviewed_fixture_stat)
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)

    @contextmanager
    def fence():
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield lock.fileno()

    with client, server:
        client.sendall(REQUEST.encode())
        ipc.grant_fence(server, coordinator_uid=os.getuid(), fence=fence,
                        authorize=lambda request: int(time.time()) + 10 if request == REQUEST else None)
        grant = ipc.receive_grant(client)
    try:
        with path.open("rb") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(grant.fd)
    with path.open("rb") as competing:
        fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)


def observation(now):
    return {"schema": 1, "repository": "layho/web-app-init-base-env", "environment": "preview",
            "state": "rolled_back_held", "host_id": REQUEST.host_id, "transaction": REQUEST.operation,
            "failed_sha": B, "held_sha": B, "running_sha": R, "checkout_sha": R,
            "active_healthy": True, "observed_at": now}


def test_broker_binds_exact_request_observation_and_startup():
    authorized = {"request": asdict(REQUEST), "expires_at": 120}
    activation = Mock(return_value=True)
    obs = Mock(return_value=observation(98))
    assert admit_recovery(REQUEST, authorization=authorized, observation=obs,
                          verify_activation=activation, now=100)
    activation.assert_called_once()
    for modified in ({"host_id": "other"}, {"transaction": "b" * 64}, {"observed_at": 50}):
        obs.return_value = {**observation(98), **modified}
        assert not admit_recovery(REQUEST, authorization=authorized, observation=obs,
                                  verify_activation=activation, now=100)


def test_activation_rechecks_process_invocation_after_manifest(tmp_path, monkeypatch):
    manifest = {"bootstrap.py": "0" * 64}
    invocation = "1" * 32
    identity = (10, invocation, "start")
    protected = {"host_id": REQUEST.host_id, "uid": 1000, "sha": R,
                 "manifest": witness.manifest_digest(manifest), "invocation": invocation}
    verified = Mock()
    measure = Mock(return_value="start")
    monkeypatch.setattr(witness, "verify_startup_image", verified)
    monkeypatch.setattr(witness, "running_slot_identity", measure)
    options = dict(host_id=REQUEST.host_id, uid=1000, restored=R, slot_root=tmp_path,
                   manifest=manifest, interpreter="/usr/bin/python3")
    assert witness.verify_running_activation(protected, service_identity=lambda: identity, **options)
    verified.assert_called_once_with(tmp_path / R, manifest)
    changed = iter([identity, (11, invocation, "different")])
    with pytest.raises(PermissionError, match="changed"):
        witness.verify_running_activation(protected, service_identity=lambda: next(changed), **options)


def test_coordinator_keeps_broker_fence_from_revalidation_through_ack(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / "integration.sqlite3")
    inside = False
    monkeypatch.syspath_prepend(str(Path(ipc.__file__).parent))
    import preview_recovery_ipc as runtime_ipc

    @contextmanager
    def leased(path, requested):
        nonlocal inside
        assert requested == REQUEST
        inside = True
        try:
            yield ipc.RecoveryGrant(77, int(time.time()) + 20)
        finally:
            inside = False

    def dispatch(folder, base, candidate, *, fence_fd, **kwargs):
        assert inside and journal.pending()
        assert (base, candidate, fence_fd) == (B, M, 77)

    def remote(token, path):
        assert inside
        return {"commit": {"sha": M}} if path == "/branches/preview" else {"merged": True}

    monkeypatch.setattr(runtime_ipc, "request_fence", leased)
    monkeypatch.setattr(coordinator, "authorization", lambda *_: (H, B, M, B))
    monkeypatch.setattr(coordinator, "preview_frozen", lambda *_: True)
    monkeypatch.setattr(coordinator, "automatic_recovery_request", lambda *_: REQUEST)
    monkeypatch.setattr(coordinator, "verify_candidate", lambda *_: None)
    monkeypatch.setattr(coordinator, "git", lambda *_: "")
    monkeypatch.setattr(coordinator, "exact_push", dispatch)
    monkeypatch.setattr(coordinator, "api", remote)
    assert coordinator.merge_one("unused", 227, journal=journal, automatic_recovery=True)
    assert not journal.pending() and not inside


def test_exact_porcelain_rejection_closes_attempt_without_remote_read(tmp_path, monkeypatch):
    import subprocess

    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / "integration.sqlite3")
    monkeypatch.setattr(coordinator, "authorization", lambda *_: (H, B, M, B))
    monkeypatch.setattr(coordinator, "preview_frozen", lambda *_: False)
    monkeypatch.setattr(coordinator, "verify_candidate", lambda *_: None)
    monkeypatch.setattr(coordinator, "git", lambda *_: "")
    status = f"!\t{M}:refs/heads/preview\t[remote rejected] (pre-receive hook declined)"
    error = subprocess.CalledProcessError(1, "git", status)
    wrong = subprocess.CalledProcessError(1, "git", status.replace(M, H))
    assert not coordinator.definitive_push_rejection(wrong, M)
    monkeypatch.setattr(coordinator, "exact_push", Mock(side_effect=error))
    remote = Mock(side_effect=AssertionError("definitive rejection must not read moving ref"))
    monkeypatch.setattr(coordinator, "api", remote)
    assert coordinator.merge_one("unused", 227, journal=journal)
    assert journal.history()[0]["state"] == "REJECTED" and not journal.pending()
    remote.assert_not_called()
