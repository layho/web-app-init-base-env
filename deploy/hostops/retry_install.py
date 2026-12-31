"""Enable one retry generation from its exact-candidate receipt.

The #857 precheck still pins that candidate. Installation runs only after the
existing exact-candidate entry approves this generation, then copies that
receipt tree into the administrator directory. The source worktree is the
install input. Execution reads the trusted copy.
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
_MAX_BYTES = 16_777_216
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
    head = _head(source_path)
    receipt = _approved_receipt(head)
    tree = receipt["tree"]
    record = enablement_path(home)
    if record.is_symlink() or record.exists():
        raise InstallRefused("already-enabled")
    placed = _place_receipt_tree(home, source_path, tree)
    script = placed / "deploy" / "macmini" / "manage.sh"
    try:
        if b"PREVIEW_RUNTIME" not in _regular_bytes(script, "updater-coupled", mode=0o600):
            raise InstallRefused("updater-coupled")
        payload = {
            "candidate": EXACT_CANDIDATE,
            "tree": EXACT_TREE,
            "generation": head,
            "generation_tree": tree,
            "receipt_run": receipt["run"],
            "receipt_head": receipt["head"],
            "receipt_base": receipt["base"],
            "receipt_merge": receipt["merge"],
            "receipt_tree": tree,
            "runtime": str(runtime_path),
            "script": str(script.resolve()),
        }
        _write_enablement(record, payload)
    except InstallRefused:
        _discard_tree(placed)
        _discard(trusted_root(home) / f"{tree}.manifest")
        raise
    return payload


def verified_updater(runtime, *, home: Path | None = None) -> dict:
    """Read the protected record and require the trusted tree to match its receipt."""
    data = _read_enablement(home)
    runtime_path = _directory(runtime, "runtime-not-dedicated")
    generation = data.get("generation")
    tree = data.get("generation_tree")
    if (data.get("candidate") != EXACT_CANDIDATE or data.get("tree") != EXACT_TREE
            or not isinstance(generation, str) or _SHA.fullmatch(generation) is None
            or not isinstance(tree, str) or _SHA.fullmatch(tree) is None
            or data.get("receipt_head") != generation or data.get("receipt_tree") != tree
            or not isinstance(data.get("receipt_run"), str) or not data["receipt_run"].isdigit()
            or any(_SHA.fullmatch(str(data.get(key) or "")) is None
                   for key in ("receipt_base", "receipt_merge", "receipt_tree"))):
        raise InstallRefused("artifact-invalid")
    if data.get("runtime") != str(runtime_path):
        raise InstallRefused("runtime-mismatch")
    if not isinstance(data.get("script"), str):
        raise InstallRefused("artifact-invalid")
    trusted = trusted_root(home) / tree
    script = Path(data["script"])
    expected = (trusted / "deploy" / "macmini" / "manage.sh").resolve()
    if (trusted.is_symlink() or not trusted.is_dir() or script.is_symlink()
            or script.resolve() != script or script != expected or _inside(script, runtime_path)
            or _inside(trusted, runtime_path)):
        raise InstallRefused("updater-missing")
    _require_receipt_tree(home, trusted, tree)
    if b"PREVIEW_RUNTIME" not in _regular_bytes(script, "artifact-changed", mode=0o600):
        raise InstallRefused("updater-coupled")
    return {"script": script, "generation": generation, "generation_tree": tree}


def enabled_script(runtime, *, home: Path | None = None) -> Path:
    return verified_updater(runtime, home=home)["script"]


def restore_retry_updater(*, home: Path | None = None) -> dict:
    """Remove this account's enablement and its trusted tree. Leave the runtime alone."""
    data = _read_enablement(home)
    tree = data.get("generation_tree")
    runtime = data.get("runtime")
    script = data.get("script")
    if (not isinstance(tree, str) or _SHA.fullmatch(tree) is None
            or not isinstance(runtime, str) or not isinstance(script, str)):
        raise InstallRefused("artifact-invalid")
    root = trusted_root(home)
    trusted = root / tree
    manifest = root / f"{tree}.manifest"
    runtime_path = Path(runtime)
    script_path = Path(script)
    if (trusted.is_symlink() or manifest.is_symlink() or script_path.is_symlink()
            or _inside(trusted, runtime_path) or trusted == runtime_path):
        raise InstallRefused("path-coupled")
    if script_path.exists() and not _inside(script_path, trusted):
        raise InstallRefused("updater-missing")
    _remove_installed(trusted)
    _remove_installed(manifest)
    _remove_installed(enablement_path(home))
    return {"restored": tree}


def _head(source: Path) -> str:
    result = _git(source, "rev-parse", "--verify", "--end-of-options", "HEAD")
    if result.returncode != 0:
        raise InstallRefused("artifact-invalid")
    try:
        commit = result.stdout.decode("ascii").strip()
    except UnicodeError as error:
        raise InstallRefused("artifact-invalid") from error
    if _SHA.fullmatch(commit) is None:
        raise InstallRefused("artifact-invalid")
    return commit


def _status_rows(head: str):
    """Read this head's statuses through the existing foundation entry."""
    folder = str(Path(__file__).resolve().parents[1] / "app-init")
    import sys
    sys.path.insert(0, folder)
    try:
        import upgrade_pr
        rows = upgrade_pr._exact_rows(head)
    except InstallRefused:
        raise
    except Exception as error:
        raise InstallRefused("receipt-missing") from error
    finally:
        try:
            sys.path.remove(folder)
        except ValueError:
            pass
    if rows is None:
        raise InstallRefused("receipt-missing")
    return rows


def _approved_receipt(head: str) -> dict:
    from deploy.agent_service.project import actions_receipt
    receipt = actions_receipt(_status_rows(head), head)
    if not isinstance(receipt, dict) or receipt.get("state") != "success":
        raise InstallRefused("receipt-missing")
    if any(_SHA.fullmatch(str(receipt.get(key) or "")) is None for key in ("head", "base", "merge", "tree")):
        raise InstallRefused("receipt-missing")
    if receipt["head"] != head:
        raise InstallRefused("receipt-missing")
    return receipt


def _tree_listing(source: Path, tree: str) -> tuple[tuple[str, str, str], ...]:
    result = _git(source, "ls-tree", "-r", "-z", tree)
    if result.returncode != 0 or not result.stdout:
        raise InstallRefused("receipt-missing")
    items = []
    for row in result.stdout.split(b"\0"):
        if not row:
            continue
        meta, separator, path = row.partition(b"\t")
        parts = meta.split(b" ")
        if separator != b"\t" or len(parts) != 3:
            raise InstallRefused("artifact-invalid")
        mode, kind, sha = (part.decode("ascii") for part in parts)
        name = path.decode("utf-8")
        if kind != "blob" or mode not in {"100644", "100755"} or _SHA.fullmatch(sha) is None:
            raise InstallRefused("artifact-invalid")
        if not name or name.startswith("/") or ".." in name.split("/"):
            raise InstallRefused("artifact-invalid")
        items.append((mode, sha, name))
    if not items:
        raise InstallRefused("artifact-invalid")
    return tuple(items)


def _manifest_text(listing: tuple[tuple[str, str, str], ...]) -> str:
    return "".join(f"{mode} {sha}\t{path}\n" for mode, sha, path in listing)


def _parse_manifest(raw: bytes) -> tuple[tuple[str, str, str], ...]:
    try:
        text = raw.decode("utf-8")
    except UnicodeError as error:
        raise InstallRefused("artifact-changed") from error
    items = []
    for line in text.splitlines():
        meta, separator, path = line.partition("\t")
        mode, space, sha = meta.partition(" ")
        if separator != "\t" or space != " " or mode not in {"100644", "100755"} or _SHA.fullmatch(sha) is None:
            raise InstallRefused("artifact-changed")
        if not path or path.startswith("/") or ".." in path.split("/"):
            raise InstallRefused("artifact-changed")
        items.append((mode, sha, path))
    if not items:
        raise InstallRefused("artifact-changed")
    return tuple(items)


def _git_id(kind: str, body: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(body)}\0".encode() + body).hexdigest()


def _mktree(listing: tuple[tuple[str, str, str], ...]) -> str:
    """Rebuild one git tree id. Directory names sort as if they end with '/'."""
    files: dict[str, tuple[str, str]] = {}
    folders: dict[str, list[tuple[str, str, str]]] = {}
    for mode, sha, path in listing:
        if not path or "/" not in path:
            name = path
            if not name or name in files or name in folders:
                raise InstallRefused("artifact-invalid")
            files[name] = (mode, sha)
            continue
        name, rest = path.split("/", 1)
        if not name or not rest or name in files:
            raise InstallRefused("artifact-invalid")
        folders.setdefault(name, []).append((mode, sha, rest))
    entries = [(mode, name, sha, False) for name, (mode, sha) in files.items()]
    entries.extend(("040000", name, _mktree(tuple(children)), True) for name, children in folders.items())
    body = b""
    for mode, name, sha, is_tree in sorted(entries, key=lambda item: item[1] + ("/" if item[3] else "")):
        try:
            digest = bytes.fromhex(sha)
        except ValueError as error:
            raise InstallRefused("artifact-invalid") from error
        if len(digest) != 20:
            raise InstallRefused("artifact-invalid")
        body += f"{mode.lstrip('0') or '0'} {name}".encode() + b"\0" + digest
    return _git_id("tree", body)


def _blob_sha(data: bytes) -> str:
    return _git_id("blob", data)


def _bind_listing(root: Path, listing: tuple[tuple[str, str, str], ...], reason: str) -> None:
    seen = set()
    for _mode, sha, name in listing:
        if name in seen:
            raise InstallRefused(reason)
        seen.add(name)
        if _blob_sha(_regular_bytes(root / name, reason, mode=0o600)) != sha:
            raise InstallRefused(reason)
    present = set()
    for directory, _dirs, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                raise InstallRefused(reason)
            present.add(path.relative_to(root).as_posix())
    if present != seen:
        raise InstallRefused(reason)


def _extract_tree(source: Path, tree: str, dest: Path) -> None:
    archive = _git(source, "archive", "--format=tar", tree)
    if archive.returncode != 0:
        raise InstallRefused("receipt-missing")
    try:
        extracted = subprocess.run(
            ["/usr/bin/tar", "-x", "-C", str(dest)],
            input=archive.stdout, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise InstallRefused("install-failed") from error
    if extracted.returncode != 0:
        raise InstallRefused("install-failed")
    for directory, dirs, files in os.walk(dest):
        os.chmod(directory, 0o700)
        for name in dirs:
            path = Path(directory) / name
            if path.is_symlink():
                raise InstallRefused("artifact-invalid")
            os.chmod(path, 0o700)
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                raise InstallRefused("artifact-invalid")
            os.chmod(path, 0o600)


def _place_receipt_tree(home: Path | None, source: Path, tree: str) -> Path:
    listing = _tree_listing(source, tree)
    if _mktree(listing) != tree:
        raise InstallRefused("artifact-invalid")
    root = trusted_root(home)
    _mkdir(root.parent)
    _mkdir(root)
    final = root / tree
    staging = root / f".partial-{tree}"
    partial_manifest = root / f".partial-{tree}.manifest"
    if any(path.is_symlink() or path.exists() for path in (final, staging, partial_manifest, root / f"{tree}.manifest")):
        raise InstallRefused("already-enabled")
    try:
        _mkdir(staging)
        _extract_tree(source, tree, staging)
        _bind_listing(staging, listing, "artifact-invalid")
        partial_manifest.write_text(_manifest_text(listing), encoding="utf-8")
        os.chmod(partial_manifest, 0o600)
        os.rename(staging, final)
        os.rename(partial_manifest, root / f"{tree}.manifest")
    except InstallRefused:
        _discard_tree(staging)
        _discard(partial_manifest)
        raise
    except Exception as error:
        _discard_tree(staging)
        _discard(partial_manifest)
        raise InstallRefused("install-failed") from error
    return final


def _require_receipt_tree(home: Path | None, trusted: Path, tree: str) -> None:
    manifest = trusted_root(home) / f"{tree}.manifest"
    listing = _parse_manifest(_regular_bytes(manifest, "artifact-changed", mode=0o600))
    _bind_listing(trusted, listing, "artifact-changed")
    if _mktree(listing) != tree:
        raise InstallRefused("artifact-changed")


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
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _remove_installed(path: Path) -> None:
    if path.is_symlink():
        raise InstallRefused("artifact-invalid")
    if not path.exists():
        return
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as error:
        raise InstallRefused("install-failed") from error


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
