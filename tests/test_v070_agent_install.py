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
    assert args[-6:] == ["--socket-writer", "_basecodex", *EXECUTION_GUARD_ARGS,
                        "--socket-writer", "_basepreview"]
    assert public["UserName"] == "_baseagent"
    assert public["WorkingDirectory"] == "/usr/local/libexec/base-agent/current"

    guarded = plistlib.loads(template)
    guarded["ProgramArguments"].extend(EXECUTION_GUARD_ARGS)
    before = plistlib.dumps(guarded)
    assert preview_previous_definition(before, template) == before
    activated = public_preview_definition(template)
    assert preview_previous_definition(activated, template) == activated
    guarded["ProgramArguments"][-1] = "/private/tmp/untrusted"
    with pytest.raises(ValueError, match="differs"):
        preview_previous_definition(plistlib.dumps(guarded), template)


def test_public_preview_socket_roles_survive_real_process_restart():
    import json
    import pwd
    import secrets
    import subprocess
    import sys
    import tempfile
    import time

    from deploy.agent_service.install import (
        CONTROLLER_PYTHON, LocalConnection, MACOS_DEFINITION, public_preview_definition,
    )

    if sys.platform != "darwin" or not CONTROLLER_PYTHON.exists():
        pytest.skip("requires macOS Command Line Tools")
    writers = ("_basecodex", "_basepreview")
    for writer in writers:
        try:
            pwd.getpwnam(writer)
        except KeyError:
            pytest.skip("Preview maintenance users are not present")
    source = Path(__file__).resolve().parents[1]
    digest, files = artifact(source)
    profile = plistlib.loads(public_preview_definition(
        files[MACOS_DEFINITION].replace(b"__HOST_ID__", b"fixture")))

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
                    acls = subprocess.check_output(["/bin/ls", "-le", str(socket_path)], text=True)
                    for writer in writers:
                        assert f"user:{writer} allow write" in acls
                    assert "inherit" not in acls
                    assert len(subprocess.check_output(["/bin/ls", "-le", str(lock)], text=True).splitlines()) == 1
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=8)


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
