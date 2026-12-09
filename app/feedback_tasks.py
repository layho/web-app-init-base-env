"""Requirement task identity: human name, automatic next patch version, title."""
from pathlib import Path
import json
import re

NOTES = Path(__file__).with_name("release_notes.json")
NAME = re.compile(r"[^\x00-\x1f\x7f]{1,160}\Z")
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-+][A-Za-z0-9.-]+)?\Z")
TITLE_LIMIT = 240


def current_version():
    try:
        notes = json.loads(NOTES.read_text(encoding="utf-8"))
        value = notes[0]["version"]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return "0.8.0"
    return value if isinstance(value, str) and VERSION.fullmatch(value) else "0.8.0"


def next_version(base=None):
    """Next small (patch) version derived from the current running version."""
    matched = VERSION.fullmatch(base if isinstance(base, str) else current_version())
    if matched is None:
        return None
    major, minor, patch = map(int, matched.groups())
    if patch >= 10**6:
        return None
    return f"{major}.{minor}.{patch + 1}"


def target_version_from_projection(projection):
    """Keep tasks on an unaccepted Preview release's target version.

    Once Main and Preview carry the same version, new work targets the next
    patch. The projection is produced by the existing release synchronizer;
    no task title or client-supplied value can advance the release version.
    """
    if not isinstance(projection, dict):
        return None
    current = projection.get("version")
    releases = projection.get("releases")
    if (not isinstance(releases, list) or not releases or not isinstance(releases[0], dict)
            or releases[0].get("version") != current):
        return None
    acceptance = projection.get("acceptance")
    main_sha = acceptance.get("main_sha") if isinstance(acceptance, dict) else None
    versions = projection.get("versions_by_sha")
    main_version = versions.get(main_sha) if isinstance(versions, dict) and isinstance(main_sha, str) else None
    current_parts = VERSION.fullmatch(current) if isinstance(current, str) else None
    main_parts = VERSION.fullmatch(main_version) if isinstance(main_version, str) else None
    if current_parts is None or main_parts is None:
        return None
    current_tuple = tuple(map(int, current_parts.groups()[:3]))
    main_tuple = tuple(map(int, main_parts.groups()[:3]))
    if current_tuple > main_tuple:
        return current
    if current_tuple == main_tuple:
        return next_version(current)
    return None


def clean_name(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("任务名称格式无效")
    value = value.strip()
    if not value or len(value) > 160 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("任务名称需为 1-160 个字符且不能包含控制字符")
    return value


def task_identity(task_name, version_enabled, *, target_version=None):
    name = clean_name(task_name)
    if name is None:
        return None, None, False
    version = (target_version if target_version is not None else next_version()) if version_enabled else None
    if version_enabled and (not isinstance(version, str) or VERSION.fullmatch(version) is None):
        version = None
    if version_enabled and version is None:
        raise ValueError("当前版本号无法生成下一小版本")
    return name, version, bool(version_enabled)


def issue_title(entry):
    """Human title when the requirement supplied a task name; legacy marker otherwise."""
    name = getattr(entry, "task_name", None)
    if isinstance(name, str) and name.strip():
        version = getattr(entry, "version", None)
        title = (f"[V{version}] " if isinstance(version, str) and version else "") + name.strip()
        return title[:TITLE_LIMIT]
    return f"[APP-FEEDBACK #{entry.id}] {entry.category}"
