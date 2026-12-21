"""The bridge upgrade accepts only a clean coordinator commit with matching pins."""

import base64
import hashlib
import json
import os
import plistlib
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from deploy.agent_service.executors import CHECK_SOURCE
from deploy.agent_service.release_upgrade import (
    CHECK_SHA256, UpgradeRefused, commit_is_preview, decide, launcher_action,
    read_pins, retarget_launcher,
)

ROOT = Path(__file__).resolve().parents[1]


def test_reviewed_checker_pin_matches_the_executor_source():
    assert hashlib.sha256(CHECK_SOURCE.encode()).hexdigest() == CHECK_SHA256
    assert len(CHECK_SOURCE.encode()) == 1681


def test_pins_must_be_unique():
    text = (ROOT / "deploy/agent_service/macos_executor.py").read_text(encoding="utf-8")
    digest, installer = read_pins(text)
    assert len(digest) == 64 and len(installer) == 64
    try:
        read_pins(text + '\nDIGEST = "' + "a" * 64 + '"\n')
    except UpgradeRefused as error:
        assert "not unique" in str(error)
    else:
        raise AssertionError("duplicate pin was accepted")


def test_only_a_clean_coordinator_commit_can_upgrade():
    digest = "c" * 64
    installer = "d" * 64
    assert decide(current="a" * 64, artifact=digest, pinned_digest=digest,
                  pinned_installer=installer, installer_hash=installer,
                  clean=True, committer="MacCI", busy=False) == "upgrade"
    assert decide(current=digest, artifact=digest, pinned_digest=digest,
                  pinned_installer=installer, installer_hash=installer,
                  clean=True, committer="MacCI", busy=False) == "current"
    assert decide(current="a" * 64, artifact=digest, pinned_digest=digest,
                  pinned_installer=installer, installer_hash=installer,
                  clean=True, committer="MacCI", busy=True) == "busy"
    for kwargs in (
        {"clean": False, "committer": "MacCI", "installer_hash": installer, "artifact": digest},
        {"clean": True, "committer": "layho", "installer_hash": installer, "artifact": digest},
        {"clean": True, "committer": "MacCI", "installer_hash": "e" * 64, "artifact": digest},
        {"clean": True, "committer": "MacCI", "installer_hash": installer, "artifact": "e" * 64},
    ):
        try:
            decide(current="a" * 64, pinned_digest=digest, pinned_installer=installer, busy=False, **kwargs)
        except UpgradeRefused:
            continue
        raise AssertionError("ineligible checkout was accepted")


def test_untracked_verify_evidence_is_not_a_tracked_change():
    from deploy.agent_service.release_upgrade import _identity

    with tempfile.TemporaryDirectory() as folder:
        repo = Path(folder) / "repo"
        repo.mkdir()

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

        git("init", "-b", "preview")
        (repo / "keep.txt").write_text("ok\n", encoding="utf-8")
        git("add", "keep.txt")
        git("-c", "user.email=t@example.com", "-c", "user.name=MacCI", "commit", "-m", "base")
        evidence = repo / ".verify"
        evidence.mkdir()
        (evidence / "evidence-abc.json").write_text("{}\n", encoding="utf-8")
        clean, committer = _identity(repo)
        assert clean is True
        assert committer == "MacCI"
        (repo / "keep.txt").write_text("changed\n", encoding="utf-8")
        try:
            _identity(repo)
        except UpgradeRefused as error:
            assert "tracked change" in str(error)
        else:
            raise AssertionError("tracked edit was accepted")


def test_preview_identity_rejects_a_release_digest():
    tip = "c0782be5493f6dd4fd57b6e0ae064ebfeb1fb5de"
    assert commit_is_preview(tip, tip) is True
    for head, branch in ((tip, "a" * 40), ("c" * 64, "c" * 64), ("", "")):
        try:
            commit_is_preview(head, branch)
        except UpgradeRefused as error:
            assert "preview branch tip" in str(error)
        else:
            raise AssertionError("ineligible commit identity was accepted")


def test_launcher_action_accepts_the_installer_pin_side_effect():
    previous, target = "a" * 64, "b" * 64
    source = (
        'release = runtime / "' + previous + '"\n'
        'argv = ["/usr/bin/python3", "-I", "/usr/local/libexec/base-agent/' + previous + '/check.py"]\n'
    ).encode()
    assert launcher_action(source, target) == previous
    moved_pin = source.replace(
        b'release = runtime / "' + previous.encode() + b'"',
        b'release = runtime / "' + target.encode() + b'"',
        1,
    )
    assert launcher_action(moved_pin, target) == previous
    aligned = retarget_launcher(moved_pin, previous, target)
    assert launcher_action(aligned, target) is None
    try:
        launcher_action(source + source, target)
    except UpgradeRefused:
        pass
    else:
        raise AssertionError("two check paths were accepted")


def test_launcher_retarget_replaces_only_the_selected_release():
    previous, target = "a" * 64, "b" * 64
    source = (
        'release = runtime / "' + previous + '"\n'
        'argv = ["/usr/bin/python3", "-I", "/usr/local/libexec/base-agent/' + previous + '/check.py"]\n'
    ).encode()
    updated = retarget_launcher(source, previous, target)
    assert b'release = runtime / "' + target.encode() + b'"' in updated
    assert previous.encode() not in updated
    again = retarget_launcher(updated, previous, target)
    assert again == updated
    try:
        retarget_launcher(source + source, previous, target)
    except UpgradeRefused:
        pass
    else:
        raise AssertionError("two release pins were accepted")


def test_upgrade_job_is_a_fixed_root_interval():
    plist = plistlib.loads(
        (ROOT / "deploy/agent_service/service/com.layho.base-agent.release-upgrade.plist").read_bytes())
    assert plist["Label"] == "com.layho.base-agent.release-upgrade"
    assert plist["ProgramArguments"] == [
        "/usr/bin/python3", "-I",
        "/usr/local/libexec/base-agent-upgrade/release_upgrade.py", "--once",
    ]
    assert plist["StartInterval"] == 120
    assert "UserName" not in plist


def test_pre_lifecycle_generation_still_requires_exact_digest(tmp_path):
    import pytest
    from deploy.agent_service.release_upgrade import _artifact, _verify_generation
    old = "deploy/agent_service/store.py"
    added = "deploy/agent_service/application_lifecycle.py"
    path = tmp_path / old
    path.parent.mkdir(parents=True)
    path.write_text("version = 1")
    digest = _artifact(tmp_path, [old])
    _verify_generation(tmp_path, digest, [old, added])
    with pytest.raises(UpgradeRefused):
        _verify_generation(tmp_path, digest, [old, added, "missing.py"])
    (tmp_path / added).write_text("unexpected = True")
    with pytest.raises(UpgradeRefused):
        _verify_generation(tmp_path, digest, [old, added])
    (tmp_path / added).unlink()
    path.write_text("version = 2")
    with pytest.raises(UpgradeRefused):
        _verify_generation(tmp_path, digest, [old, added])


def test_pre_hostops_generation_retains_exact_identity(tmp_path):
    import pytest
    from deploy.agent_service.release_upgrade import _artifact, _verify_generation

    lifecycle = "deploy/agent_service/application_lifecycle.py"
    bridge = "deploy/agent_service/hostops_lifecycle.py"
    path = tmp_path / lifecycle
    path.parent.mkdir(parents=True)
    path.write_text("version = 1")
    prior = _artifact(tmp_path, [lifecycle])
    _verify_generation(tmp_path, prior, [lifecycle, bridge])
    (tmp_path / bridge).write_text("unexpected = True")
    with pytest.raises(UpgradeRefused):
        _verify_generation(tmp_path, prior, [lifecycle, bridge])


def test_preview_predecessor_cannot_override_an_independently_selected_hostops_release(tmp_path, monkeypatch):
    import pytest
    from deploy.agent_service import release_upgrade as updater

    predecessor, candidate, next_release = "a" * 64, "b" * 64, "c" * 64
    real_lstat, real_fstat = Path.lstat, os.fstat
    receipt = tmp_path / "entry-release.json"

    def trusted_state(path):
        info = real_lstat(path)
        if path == tmp_path:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
        return info

    def trusted_receipt(fd):
        info = real_fstat(fd)
        if info.st_ino == real_lstat(receipt).st_ino:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink, st_size=info.st_size)
        return info

    tmp_path.chmod(0o700)
    monkeypatch.setattr(Path, "lstat", trusted_state)
    monkeypatch.setattr(os, "fstat", trusted_receipt)
    assert not updater._owner_pinned_predecessor(candidate, predecessor, tmp_path)
    journal = {"state": "applied", "candidate_agent_runtime": candidate,
               "previous_policy": base64.b64encode(json.dumps({"trusted_digests": {"agent-runtime": predecessor}}).encode()).decode()}
    receipt.write_text(json.dumps(journal))
    receipt.chmod(0o600)
    assert updater._owner_pinned_predecessor(candidate, predecessor, tmp_path)
    assert not updater._owner_pinned_predecessor(candidate, next_release, tmp_path)
    assert not updater._owner_pinned_predecessor(next_release, predecessor, tmp_path)
    journal["state"] = "rolled_back"
    receipt.write_text(json.dumps(journal))
    assert not updater._owner_pinned_predecessor(candidate, predecessor, tmp_path)
    receipt.chmod(0o644)
    with pytest.raises(UpgradeRefused, match="receipt is untrusted"):
        updater._owner_pinned_predecessor(candidate, predecessor, tmp_path)
