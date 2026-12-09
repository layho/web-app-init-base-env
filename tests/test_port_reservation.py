"""W10-C port reservation tests: atomic reserve, conflict, release, inventory."""
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "app-init"))
import port_reservation as p


def free_port():
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_reserve_conflict_and_release(tmp_path):
    port = free_port()
    reserved = p.reserve(tmp_path, port, "panel", "preview")
    assert reserved["port"] == port and reserved["app"] == "panel"
    assert p.reservation(tmp_path, port)["environment"] == "preview"
    # idempotent for the same owner
    assert p.reserve(tmp_path, port, "panel", "preview") == reserved
    # other applications are refused
    with pytest.raises(p.PortError, match="reserved by panel"):
        p.reserve(tmp_path, port, "other", "preview")
    with pytest.raises(p.PortError, match="another application"):
        p.release(tmp_path, port, "other")
    assert p.release(tmp_path, port, "panel") is True
    assert p.reservation(tmp_path, port) is None


def test_listening_port_is_refused(tmp_path):
    import socket
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with pytest.raises(p.PortError, match="already listening"):
            p.reserve(tmp_path, port, "panel", "main")


def test_reservation_file_is_private(tmp_path):
    port = free_port()
    p.reserve(tmp_path, port, "panel", "preview", now=100)
    entry = tmp_path / "port-reservations" / f"{port}.json"
    assert stat.S_IMODE(entry.stat().st_mode) == 0o600
    items = p.inventory(tmp_path)
    assert items and items[0]["port"] == port and items[0]["listening"] is False


def test_reserve_secures_shared_parent_and_existing_registry(tmp_path):
    root = tmp_path / "resources"
    root.mkdir(mode=0o755)
    port = free_port()

    p.reserve(root, port, "panel", "main")

    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "port-reservations").stat().st_mode) == 0o700


def test_first_reserve_creates_private_shared_parent(tmp_path):
    root = tmp_path / "new-resources"

    p.reserve(root, free_port(), "panel", "main")

    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "port-reservations").stat().st_mode) == 0o700


def test_reserve_refuses_root_user_ownership_mismatch(tmp_path, monkeypatch):
    root = tmp_path / "resources"
    root.mkdir(mode=0o700)
    owner = root.stat().st_uid
    foreign_uid = 0 if owner != 0 else owner + 1000
    monkeypatch.setattr(p.os, "getuid", lambda: foreign_uid)

    with pytest.raises(p.PortError, match="unsafe reservation directory"):
        p.reserve(root, free_port(), "panel", "main")


def test_failed_reservation_removes_staging_file(tmp_path, monkeypatch):
    root = tmp_path / "resources"

    def fail_link(*_args):
        raise OSError("injected interruption")

    monkeypatch.setattr(p.os, "link", fail_link)
    with pytest.raises(OSError, match="injected interruption"):
        p.reserve(root, free_port(), "panel", "main")

    assert list((root / "port-reservations").glob(".*.staging")) == []


def test_reserve_refuses_symlink_registry_root(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    root = tmp_path / "resources"
    root.symlink_to(target, target_is_directory=True)

    with pytest.raises(p.PortError, match="unsafe reservation directory"):
        p.reserve(root, free_port(), "panel", "main")


def test_invalid_inputs(tmp_path):
    with pytest.raises(p.PortError, match="range"):
        p.reserve(tmp_path, 80, "panel", "preview")
    with pytest.raises(p.PortError, match="label"):
        p.reserve(tmp_path, free_port(), "", "preview")
    with pytest.raises(p.PortError, match="environment"):
        p.reserve(tmp_path, free_port(), "panel", "staging")
