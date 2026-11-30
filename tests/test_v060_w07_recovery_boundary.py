"""V0.6.0 prototype tests. Do not use a live GitHub remote or live installation."""
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from deploy.hostops import preview_recovery_boundary as boundary
from deploy.macci.preview_journal import PreviewJournal

H, B, C = "a" * 40, "b" * 40, "c" * 40


def git(path, *args, env=None, check=True):
    clean = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(
        ["git", "-C", str(path), *map(str, args)], env={**clean, **(env or {})},
        check=check, capture_output=True, text=True, timeout=10,
    )


def test_pinned_hook_rejects_wrong_ancestor_and_allows_exact_fast_forward(tmp_path):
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
    hooks = Path(__file__).resolve().parents[1] / "deploy/macci/preview-recovery-hooks"
    args = ("-c", f"core.hooksPath={hooks}", "push", "--porcelain", remote, f"{candidate}:{ref}")
    binding = {"V060_EXPECTED_REMOTE": str(remote), "V060_EXPECTED_OLD": base,
               "V060_EXPECTED_NEW": candidate}
    rejected = git(src, *args, env=binding, check=False)
    assert rejected.returncode != 0 and "unexpected advertised update" in rejected.stderr
    assert git(remote, "rev-parse", ref).stdout.strip() == ancestor
    git(src, "push", remote, f"{base}:{ref}")
    git(src, *args, env=binding)
    assert git(remote, "rev-parse", ref).stdout.strip() == candidate


@pytest.mark.parametrize("observed_after_timeout", [B, C, "d" * 40])
def test_unknown_push_remains_pending_until_exact_remote_evidence(tmp_path, monkeypatch,
                                                                 observed_after_timeout):
    tmp_path.chmod(0o700)
    journal = PreviewJournal(tmp_path / "recovery.sqlite3")
    read = Mock(return_value=B)
    send = Mock(side_effect=subprocess.TimeoutExpired("fixture push", 1))
    monkeypatch.setattr(boundary, "protected_fence", lambda _: nullcontext())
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
    def fence(_):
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
