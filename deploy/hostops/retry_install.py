"""Enable one retry generation from the exact artifact.

The #857 precheck still pins that candidate. Installation binds the updater
and its dependency blobs from the generation that will actually run, copies
those bytes into the administrator directory, and records them in enablement.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from deploy.hostops.artifact_precheck import (
    ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_PATHS, EXACT_RECOVERABLE, EXACT_RUNNING,
    EXACT_TEST_BASELINE, EXACT_TREE, precheck,
)


BOUND_FILES = (
    "deploy/macmini/manage.sh",
    "deploy/hostops/artifact_precheck.py",
    "deploy/hostops/preview_execute.py",
    "deploy/hostops/preview_preflight.py",
    "deploy/hostops/preview_transaction.py",
    "deploy/hostops/retry_install.py",
)
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_BYTES = 2_097_152
_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


class InstallRefused(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def enablement_path(home: Path | None = None) -> Path:
    root = home if home is not None else Path.home()
    return root / ".local" / "share" / "basepreview-retry-updater" / "enablement.json"


def trusted_root(home: Path | None = None) -> Path:
    root = home if home is not None else Path.home()
    return root / ".hostops" / "retry-updater"


def install_retry_updater(source, runtime, evidence, *, home: Path | None = None) -> dict:
    """Activate the bound generation. Leave the runtime checkout untouched."""
    source_path = _directory(source, "updater-missing")
    runtime_path = _directory(runtime, "runtime-not-dedicated")
    if source_path == runtime_path or _inside(source_path, runtime_path):
        raise InstallRefused("path-coupled")
    dedicated = _directory(Path(home if home is not None else Path.home())
                           / "web-app-init-base-env-preview", "runtime-not-dedicated")
    if runtime_path != dedicated:
        raise InstallRefused("runtime-not-dedicated")
    script = source_path / "deploy" / "macmini" / "manage.sh"
    if _inside(script, runtime_path):
        raise InstallRefused("path-coupled")
    checked = precheck(
        source_path, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT,
        test_baseline=EXACT_TEST_BASELINE, running=EXACT_RUNNING,
        recoverable=EXACT_RECOVERABLE, evidence=evidence, allowed_paths=EXACT_PATHS,
    )
    if not checked.accepted:
        raise InstallRefused(checked.reason)
    commit, tree = _generation(source_path)
    files = _bound_files(source_path, commit)
    if b"PREVIEW_RUNTIME" not in files["deploy/macmini/manage.sh"]:
        raise InstallRefused("updater-coupled")
    record = enablement_path(home)
    if record.is_symlink() or record.exists():
        raise InstallRefused("already-enabled")
    placed = _place_generation(home, tree, files)
    payload = {
        "candidate": EXACT_CANDIDATE,
        "tree": EXACT_TREE,
        "generation": commit,
        "generation_tree": tree,
        "source": str(source_path),
        "runtime": str(runtime_path),
        "script": str((placed / "deploy" / "macmini" / "manage.sh").resolve()),
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    try:
        _write_enablement(record, payload)
    except InstallRefused:
        _discard_tree(placed)
        raise
    return payload


def verified_updater(runtime, *, home: Path | None = None) -> dict:
    """Read the protected record and require the executed bytes to match it."""
    data = _read_enablement(home)
    runtime_path = _directory(runtime, "runtime-not-dedicated")
    if data.get("candidate") != EXACT_CANDIDATE or data.get("tree") != EXACT_TREE:
        raise InstallRefused("artifact-invalid")
    generation = data.get("generation")
    tree = data.get("generation_tree")
    recorded = data.get("files")
    if (not isinstance(generation, str) or _SHA.fullmatch(generation) is None
            or not isinstance(tree, str) or _SHA.fullmatch(tree) is None
            or not isinstance(recorded, dict) or set(recorded) != set(BOUND_FILES)
            or any(not isinstance(value, str) or _DIGEST.fullmatch(value) is None
                   for value in recorded.values())):
        raise InstallRefused("artifact-invalid")
    if data.get("runtime") != str(runtime_path):
        raise InstallRefused("runtime-mismatch")
    if not isinstance(data.get("source"), str) or not isinstance(data.get("script"), str):
        raise InstallRefused("artifact-invalid")
    source_path = _directory(data["source"], "artifact-changed")
    if str(source_path) != data["source"] or source_path == runtime_path or _inside(source_path, runtime_path):
        raise InstallRefused("artifact-changed")
    trusted = trusted_root(home) / tree
    script = Path(data["script"])
    expected = (trusted / "deploy" / "macmini" / "manage.sh").resolve()
    if (trusted.is_symlink() or not trusted.is_dir() or script.is_symlink()
            or script.resolve() != script or script != expected or _inside(script, runtime_path)):
        raise InstallRefused("updater-missing")
    for name in BOUND_FILES:
        installed = _regular_bytes(trusted / name, "artifact-changed", mode=0o600)
        if hashlib.sha256(installed).hexdigest() != recorded[name]:
            raise InstallRefused("artifact-changed")
        if _regular_bytes(source_path / name, "artifact-changed") != installed:
            raise InstallRefused("artifact-changed")
    if b"PREVIEW_RUNTIME" not in _regular_bytes(script, "artifact-changed", mode=0o600):
        raise InstallRefused("updater-coupled")
    return {"script": script, "source": source_path, "generation": generation, "generation_tree": tree}


def enabled_script(runtime, *, home: Path | None = None) -> Path:
    return verified_updater(runtime, home=home)["script"]


def _generation(source: Path) -> tuple[str, str]:
    head = _git(source, "rev-parse", "--verify", "--end-of-options", "HEAD")
    tree = _git(source, "rev-parse", "--verify", "--end-of-options", "HEAD^{tree}")
    if head.returncode != 0 or tree.returncode != 0:
        raise InstallRefused("artifact-invalid")
    try:
        commit = head.stdout.decode("ascii").strip()
        tree_sha = tree.stdout.decode("ascii").strip()
    except UnicodeError as error:
        raise InstallRefused("artifact-invalid") from error
    if _SHA.fullmatch(commit) is None or _SHA.fullmatch(tree_sha) is None:
        raise InstallRefused("artifact-invalid")
    if _git(source, "merge-base", "--is-ancestor", EXACT_CANDIDATE, commit).returncode != 0:
        raise InstallRefused("artifact-invalid")
    return commit, tree_sha


def _bound_files(source: Path, commit: str) -> dict[str, bytes]:
    files = {}
    for name in BOUND_FILES:
        blob = _blob(source, commit, name)
        if _regular_bytes(source / name, "artifact-invalid") != blob:
            raise InstallRefused("artifact-changed")
        files[name] = blob
    return files


def _blob(source: Path, commit: str, name: str) -> bytes:
    result = _git(source, "cat-file", "blob", f"{commit}:{name}")
    if result.returncode != 0 or len(result.stdout) > _MAX_BYTES:
        raise InstallRefused("artifact-invalid")
    return result.stdout


def _place_generation(home: Path | None, tree: str, files: dict[str, bytes]) -> Path:
    root = trusted_root(home)
    _mkdir(root.parent)
    _mkdir(root)
    final = root / tree
    staging = root / f".partial-{tree}"
    if final.is_symlink() or final.exists() or staging.is_symlink() or staging.exists():
        raise InstallRefused("already-enabled")
    try:
        _mkdir(staging)
        for name, data in files.items():
            destination = staging / name
            current = staging
            for part in name.split("/")[:-1]:
                current = current / part
                _mkdir(current)
            _write_new(destination, data)
        os.rename(staging, final)
    except InstallRefused:
        _discard_tree(staging)
        raise
    except Exception as error:
        _discard_tree(staging)
        raise InstallRefused("install-failed") from error
    return final


def _write_enablement(path: Path, payload: dict) -> None:
    directory = path.parent
    staging = directory / ".enablement.json.partial"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise InstallRefused("install-failed")
        staging.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(staging, 0o600)
        os.replace(staging, path)
    except InstallRefused:
        _discard(staging)
        raise
    except Exception as error:
        _discard(staging)
        raise InstallRefused("install-failed") from error


def _read_enablement(home: Path | None) -> dict:
    path = enablement_path(home)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise InstallRefused("not-enabled") from error
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
            raise InstallRefused("not-enabled")
        raw = os.read(fd, 65537)
    finally:
        os.close(fd)
    if len(raw) > 65536:
        raise InstallRefused("not-enabled")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise InstallRefused("not-enabled") from error
    if not isinstance(data, dict):
        raise InstallRefused("not-enabled")
    return data


def _regular_bytes(path: Path, reason: str, *, mode: int | None = None) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise InstallRefused(reason) from error
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > _MAX_BYTES
                or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
            raise InstallRefused(reason)
        chunks = []
        remaining = _MAX_BYTES + 1
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > _MAX_BYTES:
        raise InstallRefused(reason)
    return data


def _write_new(path: Path, data: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        raise InstallRefused("install-failed") from error
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise InstallRefused("install-failed")
            view = view[written:]
    except InstallRefused:
        os.close(fd)
        raise
    except Exception as error:
        os.close(fd)
        raise InstallRefused("install-failed") from error
    os.close(fd)
    os.chmod(path, 0o600)


def _mkdir(path: Path) -> None:
    if path.is_symlink():
        raise InstallRefused("install-failed")
    if not path.exists():
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise InstallRefused("install-failed")


def _git(source: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["/usr/bin/git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
             "-c", "core.fsmonitor=false", "-C", str(source), *args],
            capture_output=True, timeout=30, env=_GIT_ENV,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise InstallRefused("artifact-invalid") from error


def _directory(path, reason: str) -> Path:
    candidate = Path(path)
    if candidate.is_symlink():
        raise InstallRefused(reason)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise InstallRefused(reason) from error
    if resolved.is_symlink() or not resolved.is_dir():
        raise InstallRefused(reason)
    return resolved


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent)
    except ValueError:
        return False
    return True


def _discard(staging: Path) -> None:
    try:
        if staging.is_symlink() or staging.exists():
            staging.unlink()
    except OSError:
        pass


def _discard_tree(path: Path) -> None:
    try:
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    except OSError:
        pass
