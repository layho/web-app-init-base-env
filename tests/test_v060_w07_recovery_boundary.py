"""V0.6.0 prototype tests. Do not use a live GitHub remote or live installation."""
from contextlib import nullcontext
import os
import subprocess
from unittest.mock import Mock

import pytest

from deploy.hostops import preview_recovery_boundary as boundary
from deploy.macci import merge_preview as coordinator
from deploy.macci.preview_journal import PreviewJournal

H, B, C = "a" * 40, "b" * 40, "c" * 40


def git(path, *args, env=None, check=True):
    clean = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(
        ["git", "-C", str(path), *map(str, args)], env={**clean, **(env or {})},
        check=check, capture_output=True, text=True, timeout=10,
    )


def test_coordinator_hook_rejects_wrong_ancestor_and_allows_exact_fast_forward(tmp_path, monkeypatch):
    src, remote = tmp_path / "source", tmp_path / "fixture.git"
    src.mkdir()
    remote.mkdir()
    git(src, "init")
    git(remote, "init", "--bare")
    git(src, "config", "user.email", "fixture@example.invalid")
    git(src, "config", "user.name", "Preview boundary fixture")

    def commit(message):
        git(src, "commit", "--allow-empty", "--no-gpg-sign", "-m", message)
        return git(src, "rev-parse", "HEAD").stdout.strip()

    ancestor, base, candidate = [commit(x) for x in ("ancestor", "expected", "tested")]
    ref = "refs/heads/preview"
    git(src, "push", remote, f"{ancestor}:{ref}")
    monkeypatch.setattr(coordinator, "REMOTE", str(remote))
    first_push, second_push = tmp_path / "first.git", tmp_path / "second.git"
    for attempt in (first_push, second_push):
        git(tmp_path, "clone", "--bare", src, attempt)
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero") as blocked:
        coordinator.exact_push(first_push, base, candidate)
    assert "unexpected advertised update" in blocked.value.output
    assert git(remote, "rev-parse", ref).stdout.strip() == ancestor
    git(src, "push", remote, f"{base}:{ref}")
    coordinator.exact_push(second_push, base, candidate)
    assert git(remote, "rev-parse", ref).stdout.strip() == candidate


@pytest.mark.parametrize("observed_after_timeout", [B, C, "d" * 40])
def test_unknown_push_remains_pending_until_exact_remote_evidence(tmp_path, monkeypatch,
                                                                 observed_after_timeout):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / "recovery.sqlite3")
    read = Mock(return_value=B)
    send = Mock(side_effect=subprocess.TimeoutExpired("fixture push", 1))
    monkeypatch.setattr(boundary, "protected_fence", lambda _, **kw: nullcontext())
    monkeypatch.setattr(boundary, "verify_startup_image", Mock())
    kwargs = dict(number=227, head=H, base=B, candidate=C, startup_slot=tmp_path,
                  startup_manifest={"app/entry.py": "f" * 64}, authorize=Mock(return_value=True),
                  read_preview=read, send=send)
    assert boundary.dispatch_fenced_recovery(tmp_path, journal, **kwargs) == "reconciliation_required"
    assert journal.pending() is True
    read.return_value = observed_after_timeout
    expected = "reconciled" if observed_after_timeout == C else "reconciliation_required"
    assert boundary.dispatch_fenced_recovery(tmp_path, journal, **kwargs) == expected
    assert journal.pending() is (observed_after_timeout != C)
    send.assert_called_once_with(B, C)


def test_boundary_keeps_fence_held_through_write_and_confirmation(tmp_path, monkeypatch):
    from contextlib import contextmanager

    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / "recovery.sqlite3")
    locked = False
    remote = B

    @contextmanager
    def fence(_, **kw):
        nonlocal locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def read():
        assert locked
        return remote

    def send(old, new):
        nonlocal remote
        assert locked and journal.pending() is True
        assert (old, new) == (B, C)
        remote = new

    monkeypatch.setattr(boundary, "protected_fence", fence)
    monkeypatch.setattr(boundary, "verify_startup_image", Mock())
    assert boundary.dispatch_fenced_recovery(
        tmp_path, journal, number=227, head=H, base=B, candidate=C,
        startup_slot=tmp_path, startup_manifest={"entry": "f" * 64},
        authorize=lambda *_: locked, read_preview=read, send=send,
    ) == "integrated"
    assert journal.pending() is False


def test_provisioned_fence_blocks_exact_deploy_before_local_transaction(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from deploy.hostops import preview_execute
    from deploy.hostops.preview_transaction import PreviewTransaction

    protected = tmp_path / "recovery"
    protected.mkdir()
    monkeypatch.setattr(preview_execute, "RECOVERY_DIRECTORY", protected)
    monkeypatch.setattr(preview_execute.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=550))
    fence = Mock(side_effect=BlockingIOError)
    monkeypatch.setattr(preview_execute, "protected_fence", fence)
    local = tmp_path / "local-ledger"
    transaction = PreviewTransaction(local, None, None, clock=lambda: 0,
                                     host_fence=preview_execute.exact_deployment_fence)
    with pytest.raises(BlockingIOError), transaction._locked():
        pytest.fail("deployment ignored a held recovery fence")
    assert not local.exists()
    fence.assert_called_once_with(protected, reader_gid=550)


def test_coordinator_timeout_persists_exact_attempt_and_next_tick_only_reconciles(tmp_path, monkeypatch):
    journal = PreviewJournal(tmp_path / "preview-integration.sqlite3")
    monkeypatch.setattr(coordinator, "authorization", lambda *_: (H, B, C, B))
    monkeypatch.setattr(coordinator, "preview_frozen", lambda *_: False)
    monkeypatch.setattr(coordinator, "verify_candidate", lambda *_: None)
    monkeypatch.setattr(coordinator, "git", lambda *_: "")
    push = Mock(side_effect=subprocess.TimeoutExpired("fixture push", 1))
    monkeypatch.setattr(coordinator, "exact_push", push)
    with pytest.raises(subprocess.TimeoutExpired):
        coordinator.merge_one("unused", 227, journal=journal)
    assert journal.pending()
    monkeypatch.setattr(coordinator, "ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "read_token", lambda: "unused")
    monkeypatch.setattr(coordinator.sys, "argv", ["merge_preview.py"])
    monkeypatch.setenv("MACCI_MANAGED_QUEUE", "0")
    remote = Mock(return_value={"commit": {"sha": B}})
    monkeypatch.setattr(coordinator, "api", remote)
    queue = Mock(side_effect=AssertionError("reconciliation tick must not dispatch"))
    monkeypatch.setattr(coordinator, "all_pages", queue)
    assert coordinator.main() == 1
    remote.return_value = {"commit": {"sha": C}}
    assert coordinator.main() == 0
    assert not journal.pending()
    push.assert_called_once()
    queue.assert_not_called()
