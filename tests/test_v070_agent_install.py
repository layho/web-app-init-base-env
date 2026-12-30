import plistlib
from pathlib import Path

import pytest

from deploy.agent_service.install import (
    LEGACY_FILES, PRE_BUDGET_FILES, activate, artifact, classify_service_definition,
    select, service_definition, stage, sync_service_definition, write_service_definition,
)


def test_pinned_install_rolls_back_a_failed_health_check(tmp_path):
    source = Path(__file__).resolve().parents[1]
    before, files = artifact(source)
    first = stage(tmp_path, before, files)
    assert stage(tmp_path, before, files) == first
    current = tmp_path / "current"
    observations = []

    def restart():
        observations.append(str(current.readlink()))

    activate(tmp_path, before, restart, lambda sha: sha == before)
    assert observations == [before]
    activate(tmp_path, before, restart, lambda sha: sha == before)
    assert observations == [before]

    alternate = tmp_path / "alternate"
    alternate.mkdir()
    for name, body in files.items():
        dest = alternate / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body + b"\n" if name.endswith("server.py") else body)
    after, files = artifact(alternate)
    stage(tmp_path, after, files)
    with pytest.raises(RuntimeError, match="new runtime"):
        activate(tmp_path, after, restart, lambda sha: sha == before)
    assert observations == [before, after, before]
    assert current.readlink() == Path(before)


@pytest.mark.parametrize("inventory", [LEGACY_FILES, PRE_BUDGET_FILES])
def test_new_installer_keeps_verified_older_rollback_targets(tmp_path, inventory):
    source = Path(__file__).resolve().parents[1]
    old, old_files = artifact(source, inventory)
    for name, body in old_files.items():
        destination = tmp_path / old / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    select(tmp_path, old)
    select(tmp_path, old, "known-good")
    new, new_files = artifact(source)
    stage(tmp_path, new, new_files)
    current = tmp_path / "current"
    restarts = []

    def restart():
        restarts.append(str(current.readlink()))

    with pytest.raises(RuntimeError, match="new runtime"):
        activate(tmp_path, new, restart, lambda version: version == old)
    assert current.readlink() == Path(old)
    assert restarts == [new, old]
    activate(tmp_path, new, restart, lambda version: version == new)
    assert current.readlink() == Path(new)
    assert (tmp_path / "known-good").readlink() == Path(new)


def test_explicit_rollback_uses_only_an_installed_hash_verified_generation(tmp_path, monkeypatch):
    from deploy.agent_service import install as installer

    monkeypatch.setattr(installer, "ROOT", tmp_path)
    source = Path(__file__).resolve().parents[1]
    inventory = tuple(name for name in installer.FILES if not name.endswith("/hostops_lifecycle.py"))
    prior, files = artifact(source, inventory)
    for name, body in files.items():
        target = tmp_path / prior / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    assert installer.verified_generation(tmp_path, prior) == files
    with pytest.raises(ValueError, match="exact installed public Preview generation"):
        installer.install(source, prior, "macmini-office", public_preview=True, rollback_from="a" * 64)
    with pytest.raises(ValueError, match="exact currently selected digest"):
        installer.install(tmp_path / prior, prior, "macmini-office", public_preview=True, rollback_from="unknown")
    target.write_bytes(target.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="runtime selection cannot be verified"):
        installer.install(tmp_path / prior, prior, "macmini-office", public_preview=True, rollback_from="a" * 64)


def test_socket_writer_migration_restores_the_previous_definition(tmp_path):
    source = Path(__file__).resolve().parents[1]
    new_digest, files = artifact(source)
    relative = "deploy/agent_service/service/com.layho.base-agent.plist"
    assert b"--socket-writer" in files[relative]
    assert b"<string>_basecodex</string>" in files[relative]
    old_files = dict(files)
    old_files[relative] = files[relative].replace(
        b"    <string>--socket-writer</string>\n    <string>_basecodex</string>\n",
        b"",
    )
    assert b"--socket-writer" not in old_files[relative]
    old_src = tmp_path / "old-src"
    for name, body in old_files.items():
        destination = old_src / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    old_digest, _ = artifact(old_src)
    root = tmp_path / "runtime"
    root.mkdir()
    stage(root, old_digest, old_files)
    stage(root, new_digest, files)
    select(root, old_digest)
    select(root, old_digest, "known-good")
    host = "macmini-office"
    unit = tmp_path / "com.layho.base-agent.plist"
    old_definition = service_definition(root, old_digest, relative, host)
    write_service_definition(unit, old_definition)
    new_definition = service_definition(root, new_digest, relative, host)
    assert classify_service_definition(unit.read_bytes(), new_definition, old_definition) == "migrate"
    assert classify_service_definition(new_definition, new_definition, old_definition) == "current"

    def restart():
        sync_service_definition(root, unit, relative, host)

    with pytest.raises(RuntimeError, match="new runtime"):
        activate(root, new_digest, restart, lambda version: version == old_digest)
    assert root.joinpath("current").readlink() == Path(old_digest)
    assert (root / "known-good").readlink() == Path(old_digest)
    assert unit.read_bytes() == old_definition
    assert b"--socket-writer" not in unit.read_bytes()

    activate(root, new_digest, restart, lambda version: version == new_digest)
    assert root.joinpath("current").readlink() == Path(new_digest)
    assert (root / "known-good").readlink() == Path(new_digest)
    assert unit.read_bytes() == new_definition
    args = plistlib.loads(unit.read_bytes())["ProgramArguments"]
    assert args[args.index("--socket") + 1].endswith("service.sock")
    assert args[args.index("--socket-writer") + 1] == "_basecodex"
    assert plistlib.loads(unit.read_bytes())["UserName"] == "_baseagent"
    assert "file_inherit" not in unit.read_bytes().decode()


def test_public_preview_profile_preserves_executor_and_approved_guard():
    from deploy.agent_service.install import (
        CONTROLLER_PYTHON, EXECUTION_GUARD_ARGS, MACOS_DEFINITION,
        preview_previous_definition, public_preview_definition,
    )

    source = Path(__file__).resolve().parents[1]
    template = (source / MACOS_DEFINITION).read_bytes().replace(b"__HOST_ID__", b"macmini-office")
    public = plistlib.loads(public_preview_definition(template))
    args = public["ProgramArguments"]
    assert args[:4] == [str(CONTROLLER_PYTHON), "-I", "-B", "-c"]
    assert args[-8:] == ["--socket-writer", "_basecodex", *EXECUTION_GUARD_ARGS,
                        "--socket-writer", "_basepreview", "--socket-writer", "layho"]
    assert public["UserName"] == "_baseagent"
    assert public["WorkingDirectory"] == "/usr/local/libexec/base-agent/current"
    assert "file_inherit" not in public_preview_definition(template).decode()
    with pytest.raises(ValueError, match="unsafe"):
        public_preview_definition(template, "layho")

    guarded = plistlib.loads(template)
    guarded["ProgramArguments"].extend(EXECUTION_GUARD_ARGS)
    before = plistlib.dumps(guarded)
    assert preview_previous_definition(before, template) == before
    legacy = public_preview_definition(template, ("_basepreview",))
    assert preview_previous_definition(legacy, template) == legacy
    activated = public_preview_definition(template)
    assert preview_previous_definition(activated, template) == activated
    guarded["ProgramArguments"][-1] = "/private/tmp/untrusted"
    with pytest.raises(ValueError, match="differs"):
        preview_previous_definition(plistlib.dumps(guarded), template)
    with pytest.raises(ValueError, match="differs"):
        preview_previous_definition(activated.replace(b"layho", b"other"), template)


def test_public_preview_socket_roles_survive_real_process_restart():
    import json
    import pwd
    import secrets
    import stat
    import subprocess
    import sys
    import tempfile
    import time

    from deploy.agent_service.install import (
        CONTROLLER_PYTHON, LocalConnection, MACOS_DEFINITION, public_preview_definition,
    )

    if sys.platform != "darwin" or not CONTROLLER_PYTHON.exists():
        pytest.skip("requires macOS Command Line Tools")
    source = Path(__file__).resolve().parents[1]
    digest, files = artifact(source)
    profile = plistlib.loads(public_preview_definition(
        files[MACOS_DEFINITION].replace(b"__HOST_ID__", b"fixture")))
    program = profile["ProgramArguments"]
    writers = tuple(program[index + 1] for index, item in enumerate(program) if item == "--socket-writer")
    assert writers == ("_basecodex", "_basepreview", "layho")
    for writer in writers:
        try:
            pwd.getpwnam(writer)
        except KeyError:
            pytest.skip("Preview maintenance users are not present")

    with tempfile.TemporaryDirectory(prefix="ba-sock.", dir="/private/tmp") as short:
        work = Path(short)
        release = stage(work, digest, files)
        replacements = {"--state": work / "state", "--execution-guards": work / "guards",
                        "--socket": work / "service.sock", "--controller-token-file": work / "controller"}
        for option in ("--state", "--execution-guards"):
            replacements[option].mkdir(mode=0o700)
        secret = secrets.token_urlsafe(32)
        credential = replacements["--controller-token-file"]
        credential.touch(mode=0o600)
        credential.write_text(secret)
        args = profile["ProgramArguments"]
        for option, path in replacements.items():
            args[args.index(option) + 1] = str(path)
        socket_path = replacements["--socket"]
        lock = work / "service.sock.lock"
        inodes = []

        for _ in range(2):
            with (work / "start.log").open("wb") as log:
                process = subprocess.Popen(args, cwd=release, env={"PATH": "/usr/bin:/bin"},
                                           stdout=log, stderr=subprocess.STDOUT)
                try:
                    for attempt in range(50):
                        if process.poll() is not None:
                            pytest.fail((work / "start.log").read_text())
                        try:
                            conn = LocalConnection(socket_path)
                            try:
                                conn.request("GET", "/v1/health")
                                response = conn.getresponse()
                                if response.status == 200 and json.load(response).get("release") == digest:
                                    break
                            finally:
                                conn.close()
                        except OSError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("staged Controller did not publish its expected health")
                    info = socket_path.lstat()
                    inodes.append(info.st_ino)
                    assert stat.S_IMODE(info.st_mode) == 0o660
                    acls = subprocess.check_output(["/bin/ls", "-le", str(socket_path)], text=True)
                    directory_acl = subprocess.check_output(
                        ["/bin/ls", "-lde", str(socket_path.parent)], text=True)
                    for writer in writers:
                        assert acls.count(f"user:{writer} allow write") == 1
                        assert directory_acl.count(f"user:{writer} allow search") == 1
                    assert "inherit" not in acls
                    assert "inherit" not in directory_acl
                    assert "allow write" not in directory_acl
                    assert "allow search" not in acls
                    assert stat.S_IMODE(socket_path.parent.lstat().st_mode) & 0o022 == 0
                    assert len(subprocess.check_output(["/bin/ls", "-le", str(lock)], text=True).splitlines()) == 1
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=8)
        assert len(inodes) == 2 and inodes[0] != inodes[1]


def test_named_search_stays_exact_and_refuses_a_wider_ace(tmp_path):
    import os
    import socket
    import stat
    import subprocess
    import sys

    from deploy.agent_service.install import acl_entries, grant_named_search
    from deploy.agent_service.server import grant_directory_search, grant_socket_writer

    if sys.platform != "darwin":
        pytest.skip("requires macOS ACL")
    import pwd
    for name in ("layho", "_basepreview"):
        try:
            pwd.getpwnam(name)
        except KeyError:
            pytest.skip("Preview maintenance users are not present")
    directory = (tmp_path / "service").resolve()
    directory.mkdir(mode=0o750)
    directory.chmod(0o750)
    grant_named_search(directory, "layho")
    grant_named_search(directory, "layho")
    assert acl_entries(directory) == ["user:layho allow search"]
    assert stat.S_IMODE(directory.lstat().st_mode) == 0o750
    assert directory.lstat().st_uid == os.geteuid()

    inherited = (tmp_path / "inherited").resolve()
    inherited.mkdir(mode=0o750)
    subprocess.run(["/bin/chmod", "+a", "user:layho allow search,file_inherit", str(inherited)],
                   check=True, timeout=10)
    with pytest.raises(ValueError, match="wider"):
        grant_named_search(inherited, "layho")
    opened = (tmp_path / "opened").resolve()
    opened.mkdir(mode=0o750)
    opened.chmod(0o775)
    with pytest.raises(ValueError, match="unsafe"):
        grant_named_search(opened, "layho")
    linked = tmp_path / "linked"
    linked.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe"):
        grant_named_search(linked, "layho")
    with pytest.raises(ValueError, match="unsafe"):
        grant_named_search(directory, "layho,file_inherit")

    grant_directory_search(directory, "_basepreview")
    assert set(acl_entries(directory)) == {"user:layho allow search", "user:_basepreview allow search"}
    assert len(acl_entries(directory)) == 2
    with pytest.raises(RuntimeError, match="unsafe"):
        grant_directory_search(directory, "lay ho")

    import tempfile
    with tempfile.TemporaryDirectory(prefix="ba-ace.", dir="/private/tmp") as short:
        sock_dir = Path(short)
        sock_dir.chmod(0o750)
        sock_path = sock_dir / "service.sock"
        lock = sock_dir / "service.sock.lock"
        lock.write_bytes(b"")
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.bind(str(sock_path))
        sock_path.chmod(0o660)
        try:
            grant_socket_writer(sock_path, "layho")
            assert acl_entries(sock_path) == ["user:layho allow write"]
            assert stat.S_IMODE(sock_path.lstat().st_mode) == 0o660
            assert acl_entries(lock) == []
            assert acl_entries(sock_dir) == []
        finally:
            raw.close()


def test_launchd_reload_waits_out_the_bootout_overlap(monkeypatch):
    from deploy.agent_service import install

    calls = []
    prints = iter([0, 0, 1])
    bootstraps = iter([
        (1, "Bootstrap failed: 37: Operation already in progress\n"),
        (0, ""),
    ])

    def fake_run(args, **_kwargs):
        calls.append(tuple(args))
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        result = Result()
        action = args[1]
        if action == "print":
            result.returncode = next(prints)
        elif action == "bootout":
            result.returncode = 0
        elif action == "bootstrap":
            result.returncode, result.stderr = next(bootstraps)
        else:
            raise AssertionError(args)
        return result

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    monkeypatch.setattr(install.time, "sleep", lambda _seconds: None)
    install.reload_launchd_service("system/com.layho.base-agent", "/Library/LaunchDaemons/com.layho.base-agent.plist")
    assert [item[1] for item in calls] == ["print", "bootout", "print", "print", "bootstrap", "bootstrap"]


def test_launchd_reload_retries_a_bare_exit_37(monkeypatch):
    from deploy.agent_service import install

    bootstraps = iter([37, 0])

    def fake_run(args, **_kwargs):
        class Result:
            returncode = 1 if args[1] == "print" else 0
            stdout = ""
            stderr = ""
        if args[1] == "bootstrap":
            Result.returncode = next(bootstraps)
        elif args[1] != "print":
            raise AssertionError(args)
        return Result()

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    monkeypatch.setattr(install.time, "sleep", lambda _seconds: None)
    install.reload_launchd_service("system/com.layho.base-agent", "/Library/LaunchDaemons/unit.plist")
    assert list(bootstraps) == []


def test_launchd_reload_reports_a_real_bootstrap_error(monkeypatch):
    from deploy.agent_service import install

    def fake_run(args, **_kwargs):
        class Result:
            returncode = 1 if args[1] != "print" else 1
            stdout = ""
            stderr = "Bootstrap failed: 5: Input/output error\n" if args[1] == "bootstrap" else ""
        if args[1] == "print":
            Result.returncode = 1
        return Result()

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    monkeypatch.setattr(install.time, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="Input/output error"):
        install.reload_launchd_service("system/com.layho.base-agent", "/Library/LaunchDaemons/unit.plist")


def test_codex_repin_preserves_config_and_rejects_ambiguous_pin():
    from deploy.agent_service.install import retarget_codex_launcher

    old, new = "a" * 64, "b" * 64
    original = (f'from pathlib import Path\nruntime = Path("/runtime")\n'
                f'release = runtime / "{old}"\nargs = ("--execution-guards", "/guard")\n').encode()
    repinned = retarget_codex_launcher(original, old, new)
    assert repinned == original.replace(old.encode(), new.encode())
    assert retarget_codex_launcher(repinned, new, old) == original
    with pytest.raises(ValueError, match="does not pin"):
        retarget_codex_launcher(original + original, old, new)
    with pytest.raises(ValueError, match="does not pin"):
        retarget_codex_launcher(original, new, old)


def test_pre_quota_generation_is_verifiable(monkeypatch, tmp_path):
    """A validated generation created before the quota module existed keeps a
    verifiable identity through the reduced historical inventory."""
    import importlib.util
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "deploy/agent_service/install.py"
    spec = importlib.util.spec_from_file_location("agent_install_pre_quota", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.QUOTA_MODULE in module.FILES
    assert module.QUOTA_MODULE not in module.PRE_QUOTA_FILES
    assert set(module.FILES) - set(module.PRE_QUOTA_FILES) == {module.QUOTA_MODULE}
