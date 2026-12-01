"""Recovery transport tests use only local sockets and a private Git fixture."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
import fcntl
import hashlib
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
                          verify_activation=activation, clock=lambda: 100)
    activation.assert_called_once()
    for modified in ({"host_id": "other"}, {"transaction": "b" * 64}, {"observed_at": 50}):
        obs.return_value = {**observation(98), **modified}
        assert not admit_recovery(REQUEST, authorization=authorized, observation=obs,
                                  verify_activation=activation, clock=lambda: 100)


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

    monkeypatch.setattr(runtime_ipc, "require_protection_policy", lambda _: None)
    monkeypatch.setattr(runtime_ipc, "request_fence", leased)
    barrier = Mock()
    monkeypatch.setattr(runtime_ipc, "DispatchBarrier", lambda *_: barrier)
    monkeypatch.setattr(coordinator, "preview_target", lambda: {"host_id": REQUEST.host_id, "reader_uid": 501})
    monkeypatch.setattr(coordinator, "authorization", lambda *_: (H, B, M, B))
    monkeypatch.setattr(coordinator, "preview_frozen", lambda *_: True)
    monkeypatch.setattr(coordinator, "automatic_recovery_request", lambda *_: REQUEST)
    monkeypatch.setattr(coordinator, "verify_candidate", lambda *_: None)
    monkeypatch.setattr(coordinator, "git", lambda *_: "")
    monkeypatch.setattr(coordinator, "exact_push", dispatch)
    monkeypatch.setattr(coordinator, "api", remote)
    assert coordinator.merge_one("unused", 227, journal=journal, automatic_recovery=True)
    assert not journal.pending() and not inside
    assert barrier.resolve.call_args.args[1] == "INTEGRATED"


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


@pytest.mark.parametrize("managed", [True, False])
def test_reconcile_inactive_dispatch_mode_before_any_new_work(tmp_path, monkeypatch, managed):
    tmp_path.chmod(0o700)
    active, inactive = coordinator.JOURNAL_NAMES[::1 if not managed else -1]
    old = PreviewJournal(tmp_path / inactive)
    old.prepare(227, H, B, M)
    assert not (tmp_path / active).exists()
    monkeypatch.setattr(coordinator, "protected_dispatch", lambda: nullcontext(None))
    monkeypatch.setattr(coordinator, "ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "read_token", lambda: "unused")
    monkeypatch.setattr(coordinator.sys, "argv", ["merge_preview.py"])
    monkeypatch.setenv("MACCI_MANAGED_QUEUE", "1" if managed else "0")
    remote = Mock(return_value={"commit": {"sha": B}})
    monkeypatch.setattr(coordinator, "api", remote)
    monkeypatch.setattr(coordinator, "all_pages", Mock(side_effect=AssertionError("must not dispatch")))
    assert coordinator.main() == 1
    remote.return_value = {"commit": {"sha": M}}
    assert coordinator.main() == 0
    assert not old.pending()


def test_two_legacy_attempts_are_never_ordered_by_moving_remote(tmp_path):
    tmp_path.chmod(0o700)
    journals = [PreviewJournal(tmp_path / name) for name in coordinator.JOURNAL_NAMES]
    for journal in journals:
        journal.prepare(227, H, B, M)
    remote = Mock(side_effect=AssertionError("ambiguous migration cannot infer ordering"))
    assert coordinator.reconcile_before_dispatch(journals, remote) == 1
    assert all(journal.pending() for journal in journals)


def test_slow_activation_cannot_return_stale_authority():
    times = iter([100, 100, 132])
    assert not admit_recovery(REQUEST, authorization={"request": asdict(REQUEST), "expires_at": 120},
                              observation=lambda: observation(100), verify_activation=lambda: True,
                              clock=lambda: next(times))


def test_persistent_marker_survives_descriptor_and_reader_restart(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace

    tmp_path.chmod(0o700)
    target = tmp_path / "coordinator-state"
    target.mkdir(mode=0o755)
    uid = os.getuid()
    original = Path.lstat

    def protected_fixture_ancestry(path):
        info = original(path)
        if path in target.parents:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        return info

    monkeypatch.setattr(Path, "lstat", protected_fixture_ancestry)
    ledger = tmp_path / "private-ledger"
    ledger.mkdir(mode=0o700)
    journal = PreviewJournal(ledger / coordinator.JOURNAL_NAMES[0])
    nonce = "a" * 64
    seq = journal.prepare(227, H, B, M, refusal_nonce=nonce)
    record = dict(mode=journal.path.name, seq=seq, pr=227, head=H, base=B, candidate=M,
                  dispatch_id=hashlib.sha256(nonce.encode("ascii")).hexdigest())
    lock = tmp_path / "lock"
    lock.touch()
    with lock.open("rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        ipc.DispatchBarrier(target, uid).prepare(record)
    with lock.open("rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        restarted = ipc.DispatchBarrier(target, uid)
        with pytest.raises(BlockingIOError):
            restarted.require_idle()
        assert coordinator.reconcile_dispatch_barrier((file.fileno(), restarted),
                                                        {journal.path.name: journal}, lambda: B) == 1
        assert restarted.read() == record
        from urllib.error import URLError
        with pytest.raises(URLError):
            coordinator.reconcile_dispatch_barrier(
                (file.fileno(), restarted), {journal.path.name: journal},
                Mock(side_effect=URLError("isolated network interruption")),
            )
        assert restarted.read() == record and journal.pending()
        assert journal.recorded_outcome({**record, "dispatch_id": "b" * 64}) is None
        assert coordinator.reconcile_dispatch_barrier((file.fileno(), restarted),
                                                        {journal.path.name: journal}, lambda: M) == 0
        restarted.require_idle()


def test_installed_cli_cannot_select_experimental_recovery(monkeypatch):
    monkeypatch.setattr(coordinator.sys, "argv", ["merge_preview.py", "--automatic-recovery"])
    token = Mock(side_effect=AssertionError("experimental switch should fail before credential access"))
    monkeypatch.setattr(coordinator, "read_token", token)
    with pytest.raises(SystemExit) as refusal:
        coordinator.main()
    assert refusal.value.code == 2
    token.assert_not_called()


@pytest.mark.parametrize("marked", [False, True])
def test_prearmed_crash_rejected_without_remote_even_after_marker(tmp_path, marked):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / coordinator.JOURNAL_NAMES[0])
    nonce = "3" * 64
    seq = journal.prepare(227, H, B, M, refusal_nonce=nonce, track_send=True)
    record = dict(mode=journal.path.name, seq=seq, pr=227, head=H, base=B, candidate=M,
                  dispatch_id=hashlib.sha256(nonce.encode("ascii")).hexdigest())
    barrier = Mock()
    barrier.read.return_value = record if marked else None
    reopened = PreviewJournal(journal.path)
    remote = Mock(side_effect=AssertionError("pre-armed attempt never entered Git"))
    assert coordinator.reconcile_dispatch_barrier((1, barrier), {journal.path.name: reopened}, remote) == 0
    assert reopened.recorded_outcome(record) == "REJECTED"
    remote.assert_not_called()
    if marked:
        barrier.resolve.assert_called_once_with(record, "REJECTED")
    else:
        barrier.resolve.assert_not_called()


def test_armed_crash_does_not_use_old_remote_as_no_send_proof(tmp_path):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / coordinator.JOURNAL_NAMES[0])
    seq = journal.prepare(227, H, B, M, track_send=True)
    journal.arm_send(seq)
    reopened = PreviewJournal(journal.path)
    assert coordinator.reconcile_before_dispatch([reopened], lambda: B) == 1
    assert reopened.pending()


def test_restart_cleans_marker_only_after_matching_committed_terminal(tmp_path):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / coordinator.JOURNAL_NAMES[0])
    nonce = "4" * 64
    seq = journal.prepare(227, H, B, M, refusal_nonce=nonce, track_send=True)
    journal.arm_send(seq)
    journal.confirm(227, H, B, M, M)
    record = dict(mode=journal.path.name, seq=seq, pr=227, head=H, base=B, candidate=M,
                  dispatch_id=hashlib.sha256(nonce.encode("ascii")).hexdigest())
    barrier = Mock()
    barrier.read.return_value = record
    assert coordinator.reconcile_dispatch_barrier(
        (1, barrier), {journal.path.name: PreviewJournal(journal.path)},
        Mock(side_effect=AssertionError("terminal state already proven")),
    ) == 0
    barrier.resolve.assert_called_once_with(record, "INTEGRATED")


def test_missing_policy_cannot_open_coordinator_or_deployment(tmp_path, monkeypatch):
    from deploy.hostops import preview_execute

    monkeypatch.syspath_prepend(str(Path(ipc.__file__).parent))
    monkeypatch.setattr(coordinator, "PREVIEW_CONFIG", tmp_path / "not-installed")
    monkeypatch.setattr(preview_execute, "RECOVERY_DIRECTORY", tmp_path / "not-installed/recovery")
    with pytest.raises(FileNotFoundError), coordinator.protected_dispatch():
        pytest.fail("unprovisioned coordinator entered")
    with pytest.raises(FileNotFoundError), preview_execute.exact_deployment_fence():
        pytest.fail("unprovisioned deployer entered")
