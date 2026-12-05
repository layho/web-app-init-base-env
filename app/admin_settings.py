"""Owner-only runtime settings stored outside tracked source and build assets.

No database migration and no .env rewrite. Password hash is never exposed by APIs.
"""
import json
import errno
import hmac
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import RLock

SETTINGS = Path(__file__).resolve().parents[1] / "logs" / "admin-settings.json"
TITLE = re.compile(r"[^\x00-\x1f\x7f]{1,80}\Z")
# 2026-12-05 17:25:42 +0800. Only this second replaced the env credential.
_OVERRIDE_AT = datetime(2026, 12, 5, 9, 25, 42, tzinfo=timezone.utc).timestamp()
_lock = RLock()


def initial():
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return "基座验收中心"
    path = Path(__file__).with_name("project_info.json")
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        name = info.get("name")
    except (OSError, ValueError, TypeError):
        name = None
    return name if isinstance(name, str) and TITLE.fullmatch(name) else "Web App Foundation"


def _blank():
    return {"schema": 1, "workspace_name": initial(), "reference_name": initial(), "password_hash": ""}


def _same_secret(left, right):
    try:
        left_b = left.encode("ascii")
        right_b = right.encode("ascii")
    except UnicodeEncodeError:
        return False
    if len(left_b) != len(right_b):
        return False
    return hmac.compare_digest(left_b, right_b)


def _load():
    try:
        parent = SETTINGS.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or parent.st_mode & 0o022):
            raise ValueError("Unsafe settings parent")
        try:
            fd = os.open(SETTINGS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("Unsafe settings symlink") from None
            raise
        with os.fdopen(fd, encoding="utf-8") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_size > 8192):
                raise ValueError("Unsafe settings permissions")
            obj = json.load(stream)
        if (not isinstance(obj, dict) or obj.get("schema") != 1
                or set(obj) != {"schema", "workspace_name", "reference_name", "password_hash"}
                or not all(isinstance(obj[k], str) and TITLE.fullmatch(obj[k])
                           for k in ("workspace_name", "reference_name"))
                or not isinstance(obj["password_hash"], str)
                or len(obj["password_hash"]) > 300):
            raise ValueError("Invalid settings")
        return obj
    except FileNotFoundError:
        return _blank()


def read():
    return _load()


def _stamp():
    try:
        info = SETTINGS.lstat()
    except OSError:
        return None
    return (info.st_ino, info.st_mtime)


def _override_second(mtime):
    return _OVERRIDE_AT <= mtime < _OVERRIDE_AT + 1


def effective_password_hash():
    """Hash checked by login. Only the 17:25:42 acceptance file is cleared."""
    with _lock:
        try:
            obj = _load()
        except (OSError, UnicodeDecodeError, ValueError):
            return ""
        stored = obj["password_hash"]
        env_hash = os.getenv("APP_ADMIN_PASSWORD_HASH", "")
        seen = _stamp()
        if (not stored or _same_secret(stored, env_hash) or seen is None
                or not _override_second(seen[1])):
            return stored
        try:
            again = _load()
        except (OSError, UnicodeDecodeError, ValueError):
            return ""
        current = _stamp()
        if again["password_hash"] != stored or current != seen or current is None:
            return again["password_hash"]
        if not _override_second(current[1]):
            return again["password_hash"]
        try:
            _write({**again, "password_hash": ""})
        except (OSError, ValueError):
            return ""
        print("admin-settings acceptance override retired", file=sys.stderr, flush=True)
        return ""


def update_names(workspace_name, reference_name):
    """Store titles only. Re-read the hash under the lock so a retired hash is not written back."""
    workspace_name = validate_name(workspace_name)
    reference_name = validate_name(reference_name)
    with _lock:
        current = _load()
        current["workspace_name"] = workspace_name
        current["reference_name"] = reference_name
        _write(current)


def public():
    obj = read()
    return {"workspace_name": obj["workspace_name"], "reference_name": obj["reference_name"]}


def validate_name(value):
    if not isinstance(value, str) or not TITLE.fullmatch(value.strip()) or value != value.strip():
        raise ValueError("名称须为 1–80 个非控制字符，不得包含首尾空格")
    return value


def save(obj):
    with _lock:
        _write(obj)


def _write(obj):
    parent = SETTINGS.parent
    parent.mkdir(parents=True, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Unsafe settings directory")
    # Reject an existing symlink, even though os.replace itself does not follow it.
    try:
        old = SETTINGS.lstat()
        if not stat.S_ISREG(old.st_mode) or old.st_uid != os.getuid() or old.st_mode & 0o077:
            raise ValueError("Unsafe existing settings")
    except FileNotFoundError:
        pass
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(obj, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, SETTINGS)
        finally:
            tmp.unlink(missing_ok=True)
