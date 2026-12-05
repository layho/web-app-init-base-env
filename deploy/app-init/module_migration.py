"""Business module migration template (W14-A).

Existing applications adopt the module SDK through one reviewed manifest per
module. This module inventories the current app_modules directory, validates
the manifest against the SDK contract, and produces the ownership plan that
the upgrade preflight (ownership_preflight.py) protects on every upgrade.
Hot-plugging stays forbidden: adoption is a reviewed repository change, never
a runtime mount.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

SDK_VERSION = 1
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]{1,25})?\Z")
RESERVED = {"core", "base", "foundation", "admin", "system"}
MAX_MANIFEST = 16384


class ModuleError(RuntimeError):
    pass


def validate_manifest(data):
    """One manifest = one module; every field is validated before use."""
    if not isinstance(data, dict):
        raise ModuleError("manifest must be an object")
    required = {"schema", "id", "version", "sdk_version", "name", "routes",
                "database_role", "owned_paths"}
    if set(data) != required or data.get("schema") != 1:
        raise ModuleError("manifest schema mismatch")
    if not isinstance(data["id"], str) or not ID.fullmatch(data["id"]) or data["id"] in RESERVED:
        raise ModuleError("invalid or reserved module id")
    if not isinstance(data["version"], str) or not VERSION.fullmatch(data["version"]):
        raise ModuleError("invalid module version")
    if data["sdk_version"] != SDK_VERSION:
        raise ModuleError("incompatible SDK version")
    if not isinstance(data["name"], str) or not 1 <= len(data["name"]) <= 80:
        raise ModuleError("invalid module name")
    routes = data["routes"]
    if (not isinstance(routes, list) or not 1 <= len(routes) <= 100
            or not all(isinstance(route, str) and route.startswith("/") and len(route) <= 240
                       and all(re.fullmatch(r"[A-Za-z0-9_~!$&'()*+,;=:@%{}.@-]+", part)
                               for part in route[1:].split("/")) for route in routes)):
        raise ModuleError("invalid route list")
    role = data["database_role"]
    if not isinstance(role, str) or not ID.fullmatch(role) or role in RESERVED:
        raise ModuleError("invalid database role")
    owned = data["owned_paths"]
    if not isinstance(owned, list) or not 1 <= len(owned) <= 100:
        raise ModuleError("invalid owned paths")
    for path in owned:
        if not isinstance(path, str) or not path.startswith("app_modules/"):
            raise ModuleError("owned paths must live under app_modules/")
        parts = path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ModuleError("owned path escapes app_modules")
    return data


def manifest_path(app_root, module_id):
    if not ID.fullmatch(module_id):
        raise ModuleError("invalid module id")
    return Path(app_root) / "app_modules" / module_id / "module-manifest.json"


def read_manifest(app_root, module_id):
    path = manifest_path(app_root, module_id)
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ModuleError(f"manifest unreadable: {error}") from None
    if len(raw) > MAX_MANIFEST:
        raise ModuleError("manifest too large")
    try:
        return validate_manifest(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as error:
        raise ModuleError(f"manifest invalid: {error}") from None


def write_template(app_root, module_id, version, name, database_role):
    """Create the reviewed template; existing manifests are never overwritten."""
    path = manifest_path(app_root, module_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise ModuleError("manifest already exists; review instead of overwriting")
    manifest = {"schema": 1, "id": module_id, "version": version, "sdk_version": SDK_VERSION,
                "name": name, "routes": [f"/api/modules/{module_id}/items"],
                "database_role": database_role,
                "owned_paths": [f"app_modules/{module_id}"]}
    validate_manifest(manifest)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest


def inventory(app_root):
    """Read-only listing of existing modules and their manifests."""
    root = Path(app_root) / "app_modules"
    if not root.is_dir():
        return {"modules": [], "adopted": 0, "unadopted": []}
    modules = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest = entry / "module-manifest.json"
        adopted = manifest.is_file()
        modules.append({"directory": entry.name,
                        "adopted": adopted,
                        "manifest": manifest.name if adopted else None})
    return {"modules": modules,
            "adopted": sum(1 for item in modules if item["adopted"]),
            "unadopted": [item["directory"] for item in modules if not item["adopted"]]}
