"""Read-only pin of one Preview artifact.

The Gitea test baseline, the running version, and the recoverable SHA are
separate evidence. Version, health, build SHA, and the deployment record
must agree. Missing evidence is rejected. This module does not install,
contact the host, write a checkout, or request an update.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import subprocess


ALLOWED_CHECKOUT = "/Users/_basepreview/web-app-init-base-env-preview"
EXACT_CANDIDATE = "39b1b32adb3b1a8614e773f0fc3fa461cddd3a20"
EXACT_TREE = "39c13ce998f6a58b8177b7d40378de1216dc495a"
EXACT_TEST_BASELINE = "0e0e9a85331ff326622206f9b19bd6bcba6ecbbd"
EXACT_RUNNING = "2c79fb3cb4c84a0897571147b79dbc6d9a0b91d0"
EXACT_RECOVERABLE = "2c79fb3cb4c84a0897571147b79dbc6d9a0b91d0"
EXACT_PATHS = frozenset({
    "deploy/hostops/preview_execute.py",
    "deploy/hostops/preview_transaction.py",
    "deploy/macmini/manage.sh",
    "tests/test_deploy_script.py",
    "tests/test_v060_w07_preview_transaction.py",
})

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_RECORD = re.compile(
    r"(?:update_test_build_failed|update_restart_failed|update_dependencies_failed|"
    r"host_test_failed|frontend_build_failed) rollback=([0-9a-f]{40}) "
    r"at=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z"
)
_CORE_KEYS = {
    b"core.repositoryformatversion", b"core.filemode", b"core.bare",
    b"core.logallrefupdates", b"core.ignorecase", b"core.precomposeunicode",
    b"core.symlinks",
}
_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


class _Refuse(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


@dataclass(frozen=True)
class ArtifactPrecheck:
    accepted: bool
    reason: str
    candidate: str
    tree: str
    checkout: str
    test_baseline: str
    running: str
    recoverable: str
    paths: tuple[str, ...]


def precheck(source, candidate: str, tree: str, checkout: str, *,
             test_baseline: str, running: str, recoverable: str, evidence,
             allowed_paths) -> ArtifactPrecheck:
    """Bind the three SHAs to read-only evidence, then compare the Git tree."""
    pins = (_text(candidate), _text(tree), _text(checkout), _text(test_baseline),
            _text(running), _text(recoverable))
    try:
        paths = _check(Path(source), *pins, evidence, allowed_paths)
    except _Refuse as refused:
        return ArtifactPrecheck(False, refused.reason, *pins, ())
    return ArtifactPrecheck(True, "accepted", *pins, paths)


def _check(source: Path, candidate: str, tree: str, checkout: str, test_baseline: str,
           running: str, recoverable: str, evidence, allowed_paths) -> tuple[str, ...]:
    if not all(_SHA.fullmatch(pin) for pin in (candidate, tree, test_baseline, running, recoverable)):
        raise _Refuse("evidence-insufficient")
    if checkout != ALLOWED_CHECKOUT or os.path.abspath(source) == checkout:
        raise _Refuse("checkout-not-allowed" if checkout != ALLOWED_CHECKOUT else "evidence-insufficient")
    if not isinstance(allowed_paths, (set, frozenset)) or not allowed_paths:
        raise _Refuse("evidence-insufficient")
    if any(not _relative(path) for path in allowed_paths):
        raise _Refuse("evidence-insufficient")
    observed, recorded, record_sha = _evidence(evidence, checkout)
    if observed != running:
        raise _Refuse("running-mismatch")
    if recorded != recoverable:
        raise _Refuse("recoverable-mismatch")
    if record_sha != test_baseline:
        raise _Refuse("evidence-insufficient")
    if test_baseline in {running, recoverable}:
        raise _Refuse("baseline-used-as-rollback")
    if running != recoverable:
        raise _Refuse("running-not-recoverable")
    _git_config(source)
    if _object(source, candidate + "^{commit}") != candidate:
        raise _Refuse("candidate-invalid")
    if _object(source, candidate + "^{tree}") != tree or _kind(source, tree) != "tree":
        raise _Refuse("tree-mismatch")
    if _object(source, test_baseline + "^{commit}") != test_baseline:
        raise _Refuse("evidence-insufficient")
    if _git(source, "merge-base", "--is-ancestor", test_baseline, candidate).returncode != 0:
        raise _Refuse("baseline-not-ancestor")
    if _object(source, recoverable + "^{commit}") != recoverable:
        raise _Refuse("recoverable-invalid")
    if _object(source, running + "^{commit}") != running:
        raise _Refuse("running-invalid")
    changed = _diff(source, test_baseline, candidate)
    if not changed or not set(changed) <= set(allowed_paths):
        raise _Refuse("evidence-insufficient" if not changed else "path-not-allowed")
    return changed


def _evidence(evidence, checkout: str) -> tuple[str, str, str]:
    if not isinstance(evidence, (str, Path)):
        raise _Refuse("evidence-insufficient")
    root = Path(evidence)
    if os.path.abspath(root) == checkout:
        raise _Refuse("evidence-insufficient")
    info = _lstat(root)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or not _private(info):
        raise _Refuse("evidence-insufficient")
    version = _json(root / "version.json")
    health = _json(root / "health.json")
    deployment = _json(root / "deployment.json")
    try:
        build = _read(root / "build-sha.txt").decode("ascii")
    except UnicodeDecodeError:
        raise _Refuse("evidence-insufficient") from None
    if build.endswith("\n"):
        build = build[:-1]
    observed = version.get("running_sha")
    if not isinstance(observed, str) or not _SHA.fullmatch(observed) or observed != build:
        raise _Refuse("version-mismatch")
    if "status" not in health:
        raise _Refuse("evidence-insufficient")
    if health.get("status") != "ok":
        raise _Refuse("health-not-ok")
    if (deployment.get("context") != "macmini/deployment-v1"
            or deployment.get("state", deployment.get("status")) != "failure"):
        raise _Refuse("evidence-insufficient")
    creator = deployment.get("creator")
    if not isinstance(creator, dict) or creator.get("login") != "layho":
        raise _Refuse("evidence-insufficient")
    record_sha = deployment.get("sha")
    if not isinstance(record_sha, str) or not _SHA.fullmatch(record_sha):
        raise _Refuse("evidence-insufficient")
    matched = _RECORD.fullmatch(str(deployment.get("description") or ""))
    if matched is None:
        raise _Refuse("evidence-insufficient")
    return observed, matched.group(1), record_sha


def _json(path: Path):
    try:
        value = json.loads(_read(path).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _Refuse("evidence-insufficient") from None
    if not isinstance(value, dict):
        raise _Refuse("evidence-insufficient")
    return value


def _read(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _Refuse("evidence-insufficient") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size > 65536):
            raise _Refuse("evidence-insufficient")
        data = os.read(fd, 65537)
    finally:
        os.close(fd)
    if len(data) > 65536:
        raise _Refuse("evidence-insufficient")
    return data


def _git_config(source: Path) -> None:
    info = _lstat(source)
    if not stat.S_ISDIR(info.st_mode) or not _private(info):
        raise _Refuse("evidence-insufficient")
    pointer = source / ".git"
    pointer_info = _lstat(pointer)
    if stat.S_ISLNK(pointer_info.st_mode) or not _private(pointer_info):
        raise _Refuse("unsafe-git-metadata")
    if stat.S_ISDIR(pointer_info.st_mode):
        if (pointer / "commondir").exists():
            raise _Refuse("unsafe-git-metadata")
        config = pointer / "config"
    elif stat.S_ISREG(pointer_info.st_mode):
        config = _worktree_config(source, pointer)
    else:
        raise _Refuse("unsafe-git-metadata")
    config_info = _lstat(config)
    if not stat.S_ISREG(config_info.st_mode) or not _private(config_info):
        raise _Refuse("unsafe-git-metadata")
    listed = _git(Path("/"), "config", "--file", str(config), "--no-includes",
                  "--null", "--name-only", "--list")
    if listed.returncode != 0:
        raise _Refuse("unsafe-git-metadata")
    for key in filter(None, listed.stdout.split(b"\0")):
        if key in _CORE_KEYS or re.fullmatch(rb"remote\.origin\.(url|fetch)", key):
            continue
        if re.fullmatch(rb"branch\.[A-Za-z0-9_./-]+\.(remote|merge)", key):
            continue
        raise _Refuse("unsafe-git-metadata")


def _worktree_config(source: Path, pointer: Path) -> Path:
    raw = pointer.read_bytes()
    if len(raw) > 512 or not raw.startswith(b"gitdir: "):
        raise _Refuse("unsafe-git-metadata")
    location = raw[8:].decode("ascii").strip()
    git_dir = Path(location) if location.startswith("/") else source / location
    info = _lstat(git_dir)
    if not stat.S_ISDIR(info.st_mode) or not _private(info):
        raise _Refuse("unsafe-git-metadata")
    common_file = git_dir / "commondir"
    common_info = _lstat(common_file)
    if not stat.S_ISREG(common_info.st_mode) or not _private(common_info):
        raise _Refuse("unsafe-git-metadata")
    relative = common_file.read_text(encoding="ascii").strip()
    if not relative or relative.startswith("/") or "\n" in relative:
        raise _Refuse("unsafe-git-metadata")
    common = _directory(git_dir / relative)
    return common / "config"


def _diff(source: Path, baseline: str, candidate: str) -> tuple[str, ...]:
    result = _git(source, "diff", "--no-renames", "--name-only", "-z", baseline, candidate)
    if result.returncode != 0:
        raise _Refuse("evidence-insufficient")
    names = []
    for item in result.stdout.split(b"\0"):
        if not item:
            continue
        try:
            name = item.decode("utf-8")
        except UnicodeDecodeError:
            raise _Refuse("path-not-allowed") from None
        if not _relative(name):
            raise _Refuse("path-not-allowed")
        names.append(name)
    return tuple(sorted(set(names)))


def _object(source: Path, spec: str) -> str:
    result = _git(source, "rev-parse", "--verify", "--end-of-options", spec)
    if result.returncode != 0:
        return ""
    return result.stdout.decode("ascii").strip()


def _kind(source: Path, sha: str) -> str:
    result = _git(source, "cat-file", "-t", sha)
    if result.returncode != 0:
        return ""
    return result.stdout.decode("ascii").strip()


def _git(source: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["/usr/bin/git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
             "-c", "core.fsmonitor=false", "-C", str(source), *args],
            capture_output=True, timeout=30, env=_ENV,
        )
    except (OSError, subprocess.SubprocessError):
        raise _Refuse("evidence-insufficient") from None


def _directory(path: Path) -> Path:
    info = _lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or not _private(info):
        raise _Refuse("unsafe-git-metadata")
    return path


def _lstat(path: Path):
    try:
        return path.lstat()
    except OSError:
        raise _Refuse("evidence-insufficient") from None


def _private(info) -> bool:
    return info.st_uid == os.getuid() and not info.st_mode & 0o022


def _relative(path: str) -> bool:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return False
    parts = path.split("/")
    return all(parts) and ".." not in parts and "." not in parts


def _text(value) -> str:
    return value if isinstance(value, str) else ""
