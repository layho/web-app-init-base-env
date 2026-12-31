"""Enable the retry updater from the verified exact artifact.

Installation records the updater's code source and the dedicated runtime
checkout. It does not take the update lock and it does not run a retry.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat

from deploy.hostops.artifact_precheck import (
    ALLOWED_CHECKOUT, EXACT_CANDIDATE, EXACT_PATHS, EXACT_RECOVERABLE, EXACT_RUNNING,
    EXACT_TEST_BASELINE, EXACT_TREE, precheck,
)


class InstallRefused(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def enablement_path(home: Path | None = None) -> Path:
    root = home if home is not None else Path.home()
    return root / ".local" / "share" / "basepreview-retry-updater" / "enablement.json"


def install_retry_updater(source, runtime, evidence, *, home: Path | None = None) -> dict:
    """Activate the updater after the #857 precheck. Leave the checkout untouched."""
    source_path = _directory(source, "updater-missing")
    runtime_path = _directory(runtime, "runtime-not-dedicated")
    if source_path == runtime_path or _inside(source_path, runtime_path):
        raise InstallRefused("path-coupled")
    dedicated = _directory(Path(home if home is not None else Path.home())
                           / "web-app-init-base-env-preview", "runtime-not-dedicated")
    if runtime_path != dedicated:
        raise InstallRefused("runtime-not-dedicated")
    script = source_path / "deploy" / "macmini" / "manage.sh"
    if script.is_symlink() or not script.is_file() or "PREVIEW_RUNTIME" not in script.read_text(encoding="utf-8"):
        raise InstallRefused("updater-missing" if not script.is_file() else "updater-coupled")
    if _inside(script, runtime_path):
        raise InstallRefused("path-coupled")
    checked = precheck(
        source_path, EXACT_CANDIDATE, EXACT_TREE, ALLOWED_CHECKOUT,
        test_baseline=EXACT_TEST_BASELINE, running=EXACT_RUNNING,
        recoverable=EXACT_RECOVERABLE, evidence=evidence, allowed_paths=EXACT_PATHS,
    )
    if not checked.accepted:
        raise InstallRefused(checked.reason)
    path = enablement_path(home)
    if path.is_symlink() or path.exists():
        raise InstallRefused("already-enabled")
    payload = {
        "candidate": EXACT_CANDIDATE,
        "tree": EXACT_TREE,
        "source": str(source_path),
        "runtime": str(runtime_path),
        "script": str(script.resolve()),
    }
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
    return payload


def enabled_script(runtime, *, home: Path | None = None) -> Path:
    path = enablement_path(home)
    if path.is_symlink() or not path.is_file():
        raise InstallRefused("not-enabled")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallRefused("not-enabled") from error
    runtime_path = _directory(runtime, "runtime-not-dedicated")
    script = Path(str(data.get("script") or ""))
    source = Path(str(data.get("source") or ""))
    if (data.get("candidate") != EXACT_CANDIDATE or data.get("tree") != EXACT_TREE
            or data.get("runtime") != str(runtime_path) or source == runtime_path
            or _inside(script, runtime_path)):
        raise InstallRefused("runtime-mismatch")
    if script.is_symlink() or script.resolve() != script or not script.is_file():
        raise InstallRefused("updater-missing")
    return script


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
