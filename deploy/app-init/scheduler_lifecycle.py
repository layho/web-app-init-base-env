"""Generation-bound lifecycle journal for public foundation upgrade scheduling.

This module owns only scheduler registrations and their auto-merge grants. Agent
execution/source fencing remains owned by Agent Service.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import upgrade_pr

SCHEMA = 1
ENVIRONMENTS = {"main", "preview"}
STATES = {"registering", "register_failed", "active", "quiescing", "draining", "drained",
          "unregistering", "unregister_failed", "removed"}
OPERATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
APP_ID = re.compile(r"[0-9a-f]{64}\Z")


class LifecycleError(ValueError):
    def __init__(self, code, *, status=3):
        super().__init__(code)
        self.code = code
        self.status = status


def canonical_api_base(value):
    if not isinstance(value, str) or len(value) > 300:
        raise LifecycleError("identity_mismatch", status=2)
    try:
        return upgrade_pr.canonical_forge_instance(value)
    except ValueError:
        raise LifecycleError("identity_mismatch", status=2) from None


def make_identity(provider, forge_instance, repository, environment, app_id=None):
    provider = provider.lower() if isinstance(provider, str) else provider
    if (provider not in {"github", "gitea"} or not isinstance(repository, str)
            or not upgrade_pr.REPO.fullmatch(repository) or repository.lower() == upgrade_pr.FOUNDATION.lower()
            or environment not in ENVIRONMENTS):
        raise LifecycleError("identity_mismatch", status=2)
    if environment != "main":
        raise LifecycleError("unsupported_environment", status=2)
    canonical = canonical_api_base(forge_instance)
    runtime_provider, runtime_base = upgrade_pr.forge_settings()
    if provider != runtime_provider or canonical != canonical_api_base(runtime_base):
        raise LifecycleError("identity_mismatch", status=2)
    repository = repository.lower()
    expected = _app_id(provider, canonical, repository)
    if app_id is not None and app_id != expected:
        raise LifecycleError("identity_mismatch", status=2)
    return {"app_id": expected, "provider": provider, "forge_instance": canonical,
            "repository": repository, "environment": environment}


def _app_id(provider, canonical, repository):
    return hashlib.sha256(
        f"app-init-lifecycle-v1\n{provider}\n{canonical}\n{repository.lower()}".encode("utf-8")
    ).hexdigest()


def identity_from_document(identity):
    if (not isinstance(identity, dict)
            or set(identity) != {"app_id", "provider", "forge_instance", "repository", "environment"}):
        raise LifecycleError("identity_mismatch", status=2)
    provider = identity.get("provider")
    repository = identity.get("repository")
    environment = identity.get("environment")
    canonical = canonical_api_base(identity.get("forge_instance"))
    if (provider not in {"github", "gitea"} or not isinstance(repository, str)
            or not upgrade_pr.REPO.fullmatch(repository) or repository != repository.lower()
            or repository == upgrade_pr.FOUNDATION.lower() or environment != "main"):
        raise LifecycleError("identity_mismatch", status=2)
    expected = _app_id(provider, canonical, repository)
    if canonical != identity.get("forge_instance") or identity.get("app_id") != expected:
        raise LifecycleError("identity_mismatch", status=2)
    return {"app_id": expected, "provider": provider, "forge_instance": canonical,
            "repository": repository, "environment": environment}


def _identity_key(identity):
    return identity["app_id"] + ":" + identity["environment"]


def _journal_path(root):
    return Path(root) / "lifecycle-registry.json"


def _lock_path(root, name):
    return Path(root) / name


def _safe_lock(root, name, *, nonblocking=False):
    root = Path(root)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LifecycleError("unsafe_scheduler_state", status=5)
    fd = os.open(_lock_path(root, name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stream = os.fdopen(fd, "r+")
    file_info = os.fstat(fd)
    if (not stat.S_ISREG(file_info.st_mode) or file_info.st_uid != os.getuid()
            or file_info.st_mode & 0o077):
        stream.close()
        raise LifecycleError("unsafe_scheduler_state", status=5)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    except BlockingIOError:
        stream.close()
        raise
    return stream


@contextmanager
def _journal_lock(root, *, nonblocking=False):
    stream = _safe_lock(root, "lifecycle-registry.lock", nonblocking=nonblocking)
    try:
        yield
    finally:
        stream.close()


@contextmanager
def _operation_lock(root):
    stream = _safe_lock(root, "lifecycle-operation.lock")
    try:
        yield
    finally:
        stream.close()


def _serialized(function):
    @wraps(function)
    def wrapped(root, *args, **kwargs):
        with _operation_lock(root):
            return function(root, *args, **kwargs)
    return wrapped


def _load(root):
    path = _journal_path(root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"schema": SCHEMA, "registrations": {}}
    except OSError:
        raise LifecycleError("unsafe_scheduler_state", status=5) from None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 2_000_000):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        try:
            value = json.load(handle)
        except (ValueError, UnicodeError):
            raise LifecycleError("unsafe_scheduler_state", status=5) from None
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA
            or not isinstance(value.get("registrations"), dict) or len(value["registrations"]) > 1000):
        raise LifecycleError("unsafe_scheduler_state", status=5)
    for key, bucket in value["registrations"].items():
        if not isinstance(bucket, dict) or not isinstance(bucket.get("identity"), dict):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        ident = bucket["identity"]
        if (set(ident) != {"app_id", "provider", "forge_instance", "repository", "environment"}
                or ident.get("environment") != "main"
                or ident.get("provider") not in {"github", "gitea"}
                or not APP_ID.fullmatch(str(ident.get("app_id", "")))
                or not isinstance(ident.get("repository"), str)
                or ident["repository"] != ident["repository"].lower()
                or _identity_key(ident) != key):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        try:
            canonical = canonical_api_base(ident["forge_instance"])
        except (KeyError, LifecycleError):
            raise LifecycleError("unsafe_scheduler_state", status=5) from None
        if (canonical != ident["forge_instance"] or _app_id(ident.get("provider"), canonical,
                                                             ident["repository"]) != ident["app_id"]):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        generations = bucket.get("generations")
        last = bucket.get("last_generation")
        if (type(last) is not int or last < 0 or not isinstance(generations, dict)
                or len(generations) > 1000):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        gen_numbers = []
        for gen_key, item in generations.items():
            if (not isinstance(gen_key, str) or not gen_key.isdigit() or int(gen_key) < 1
                    or not isinstance(item, dict) or item.get("identity") != ident
                    or type(item.get("registration_generation")) is not int
                    or item["registration_generation"] != int(gen_key)
                    or not OPERATION_ID.fullmatch(str(item.get("registration_request_id", "")))
                    or item.get("mode") not in {"create", "observe"}
                    or item.get("state") not in STATES
                    or item.get("auto_merge") not in {"active", "revoked", "not_applicable"}
                    or (item.get("operation_id") is not None
                        and not OPERATION_ID.fullmatch(str(item["operation_id"])) )):
                raise LifecycleError("unsafe_scheduler_state", status=5)
            gen_numbers.append(int(gen_key))
        if last != max(gen_numbers, default=0):
            raise LifecycleError("unsafe_scheduler_state", status=5)
    return value


def _save(root, value):
    root = Path(root)
    blob = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(blob) > 2_000_000:
        raise LifecycleError("lifecycle_journal_too_large", status=5)
    fd, name = tempfile.mkstemp(prefix="lifecycle-registry.", suffix=".staging", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, _journal_path(root))
        dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _registration(root, identity, generation=None, request_id=None):
    value = _load(root)["registrations"].get(_identity_key(identity))
    if not isinstance(value, dict) or value.get("identity") != identity:
        raise LifecycleError("not_found")
    rows = value.get("generations")
    if not isinstance(rows, dict):
        raise LifecycleError("unsafe_scheduler_state", status=5)
    if generation is not None:
        item = rows.get(str(generation))
        if not isinstance(item, dict):
            raise LifecycleError("stale_generation")
        if item.get("identity") != identity or item.get("registration_generation") != generation:
            raise LifecycleError("identity_mismatch")
        return item
    if request_id is not None:
        for item in rows.values():
            if isinstance(item, dict) and item.get("registration_request_id") == request_id:
                if item.get("identity") != identity:
                    raise LifecycleError("identity_mismatch")
                return item
        raise LifecycleError("not_found")
    raise LifecycleError("stale_generation", status=2)


def _result(item, *, code="ok", actions_in_flight=0, pending_candidates=0):
    return {"schema": SCHEMA, "identity": item["identity"],
            "registration_generation": item["registration_generation"],
            "registration_request_id": item["registration_request_id"],
            "operation_id": (item.get("operation_id")
                             or (item.get("last_operation") or {}).get("operation_id")),
            "state": item["state"],
            "scheduler": {"actions_in_flight": actions_in_flight,
                          "pending_upgrade_candidates": pending_candidates},
            "authorization": {"auto_merge": item.get("auto_merge", "not_applicable")},
            "updated_at": item["updated_at"], "code": code}


def _pending_candidate_count(root, repository):
    path = Path(root) / ("status-" + hashlib.sha256(repository.encode()).hexdigest() + ".json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 65536):
                return None
            status = json.load(handle)
        return int(isinstance(status, dict) and isinstance(status.get("pr_url"), str)
                   and status.get("state") not in {"current", "closed_pr", "waiting_adoption"})
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, UnicodeError):
        return None


@_serialized
def register(root, identity, request_id, mode, *, legacy_repositories=()):
    identity = identity_from_document(identity)
    runtime_provider, runtime_base = upgrade_pr.forge_settings()
    if (identity["provider"] != runtime_provider
            or identity["forge_instance"] != canonical_api_base(runtime_base)):
        raise LifecycleError("identity_mismatch", status=2)
    if not OPERATION_ID.fullmatch(str(request_id)) or mode not in {"create", "observe"}:
        raise LifecycleError("invalid_payload", status=2)
    if identity["repository"] in {repo.lower() for repo in legacy_repositories}:
        raise LifecycleError("legacy_registration_conflict")
    key = _identity_key(identity)
    with _journal_lock(root):
        journal = _load(root)
        bucket = journal["registrations"].get(key)
        if bucket is None:
            bucket = {"identity": identity, "last_generation": 0, "generations": {}}
            journal["registrations"][key] = bucket
        if bucket.get("identity") != identity:
            raise LifecycleError("identity_mismatch")
        for item in bucket["generations"].values():
            if item.get("registration_request_id") == request_id:
                if item.get("identity") != identity or item.get("mode") != mode:
                    raise LifecycleError("idempotency_payload_mismatch")
                if item["state"] in {"registering", "register_failed"}:
                    if item["mode"] == "create":
                        try:
                            upgrade_pr.set_lifecycle_auto_merge(
                                identity, item["registration_generation"], "active")
                        except (OSError, ValueError):
                            item["state"] = "register_failed"
                            item["last_error"] = "authorization_write_failed"
                            item["updated_at"] = _now()
                            _save(root, journal)
                            raise LifecycleError("partial_failure", status=5) from None
                        item["auto_merge"] = "active"
                    item["state"] = "active"
                    item["updated_at"] = _now()
                    item.pop("last_error", None)
                    _save(root, journal)
                    return _result(item, code="already_applied")
                return _result(item, code="already_applied")
        active = [item for item in bucket["generations"].values()
                  if item["state"] not in {"removed"}]
        if active:
            raise LifecycleError("registration_exists")
        generation = int(bucket.get("last_generation", 0)) + 1
        item = {"identity": identity, "registration_generation": generation,
                "registration_request_id": request_id, "mode": mode,
                "state": "registering", "operation_id": None, "last_operation": None,
                "auto_merge": "not_applicable", "updated_at": _now()}
        bucket["last_generation"] = generation
        bucket["generations"][str(generation)] = item
        _save(root, journal)
        if mode == "create":
            try:
                upgrade_pr.set_lifecycle_auto_merge(identity, generation, "active")
            except (OSError, ValueError):
                item["state"] = "register_failed"
                item["last_error"] = "authorization_write_failed"
                item["updated_at"] = _now()
                _save(root, journal)
                raise LifecycleError("partial_failure", status=5) from None
            item["auto_merge"] = "active"
        item["state"] = "active"
        item["updated_at"] = _now()
        _save(root, journal)
        return _result(item)


def status(root, identity, *, generation=None, request_id=None):
    identity = identity_from_document(identity)
    if generation is None and request_id is None:
        raise LifecycleError("invalid_payload", status=2)
    item = _registration(root, identity, generation, request_id)
    active = 0
    try:
        stream = _safe_lock(root, _action_lock_name(identity), nonblocking=True)
        stream.close()
    except BlockingIOError:
        active = 1
    except LifecycleError:
        raise
    return _result(item, code="ok", actions_in_flight=active,
                   pending_candidates=_pending_candidate_count(root, identity["repository"]))


def _action_lock_name(identity):
    digest = hashlib.sha256(_identity_key(identity).encode()).hexdigest()
    return "lifecycle-action-" + digest + ".lock"


def _active_registration(root, identity, generation):
    return _registration(root, identity, generation)


@contextmanager
def mutation_guard(root, identity, generation):
    """Fence one mutating scheduler action against a concurrent quiesce."""
    identity = identity_from_document(identity)
    try:
        stream = _safe_lock(root, _action_lock_name(identity), nonblocking=True)
    except BlockingIOError:
        yield False
        return
    try:
        item = _active_registration(root, identity, generation)
        yield item["state"] == "active"
    finally:
        stream.close()


@_serialized
def quiesce(root, identity, generation, operation_id):
    identity = identity_from_document(identity)
    with _journal_lock(root):
        journal = _load(root)
        item, disposition = _operation_item_in(journal, identity, generation, operation_id)
        if disposition == "terminal":
            return _result(item, code="already_applied")
        if item["state"] == "active":
            item["state"] = "quiescing"
        elif item["state"] not in {"quiescing", "draining", "drained", "unregister_failed"}:
            raise LifecycleError("operation_mismatch")
        item["updated_at"] = _now()
        _save(root, journal)
    active = _try_action_lock(root, identity)
    if active:
        with _journal_lock(root):
            journal = _load(root)
            item = _registration_in(journal, identity, generation)
            if item["state"] == "quiescing":
                item["state"] = "draining"
                item["updated_at"] = _now()
                _save(root, journal)
        return _result(item, code="busy", actions_in_flight=1,
                       pending_candidates=_pending_candidate_count(root, identity["repository"]))
    item = _registration(root, identity, generation)
    return _result(item, code="ok", pending_candidates=_pending_candidate_count(root, identity["repository"]))


@_serialized
def drain(root, identity, generation, operation_id):
    identity = identity_from_document(identity)
    with _journal_lock(root):
        journal = _load(root)
        item, disposition = _operation_item_in(journal, identity, generation, operation_id)
        if disposition == "terminal":
            return _result(item, code="already_applied")
        if item["state"] not in {"quiescing", "draining", "drained", "unregister_failed"}:
            raise LifecycleError("not_quiesced")
    if _try_action_lock(root, identity):
        with _journal_lock(root):
            journal = _load(root)
            item = _registration_in(journal, identity, generation)
            item["state"] = "draining"
            item["updated_at"] = _now()
            _save(root, journal)
        return _result(item, code="busy", actions_in_flight=1,
                       pending_candidates=_pending_candidate_count(root, identity["repository"]))
    with _journal_lock(root):
        journal = _load(root)
        item = _registration_in(journal, identity, generation)
        if item["state"] not in {"quiescing", "draining", "drained", "unregister_failed"}:
            raise LifecycleError("not_quiesced")
        item["state"] = "drained"
        item["updated_at"] = _now()
        _save(root, journal)
    return _result(item, code="ok", pending_candidates=_pending_candidate_count(root, identity["repository"]))


@_serialized
def unregister(root, identity, generation, operation_id):
    identity = identity_from_document(identity)
    with _journal_lock(root):
        journal = _load(root)
        item, disposition = _operation_item_in(journal, identity, generation, operation_id)
        if disposition == "terminal":
            return _result(item, code="already_applied")
        if item["state"] == "removed":
            return _result(item, code="already_applied")
        if item["state"] not in {"drained", "unregister_failed", "unregistering"}:
            raise LifecycleError("not_drained", status=4)
        item["state"] = "unregistering"
        item["updated_at"] = _now()
        _save(root, journal)
    try:
        if item["mode"] == "create":
            upgrade_pr.set_lifecycle_auto_merge(identity, generation, "revoked")
    except (OSError, ValueError):
        with _journal_lock(root):
            journal = _load(root)
            item = _registration_in(journal, identity, generation)
            item["state"] = "unregister_failed"
            item["last_error"] = "authorization_revoke_failed"
            item["updated_at"] = _now()
            _save(root, journal)
        raise LifecycleError("partial_failure", status=5) from None
    with _journal_lock(root):
        journal = _load(root)
        item = _registration_in(journal, identity, generation)
        item["auto_merge"] = "revoked" if item["mode"] == "create" else "not_applicable"
        item["state"] = "removed"
        item["last_operation"] = {"operation_id": operation_id, "state": "removed"}
        item["operation_id"] = None
        item["updated_at"] = _now()
        item.pop("last_error", None)
        _save(root, journal)
    return _result(item, code="ok", pending_candidates=_pending_candidate_count(root, identity["repository"]))


@_serialized
def restore(root, identity, generation, operation_id):
    identity = identity_from_document(identity)
    with _journal_lock(root):
        journal = _load(root)
        current = _registration_in(journal, identity, generation)
        last_operation = current.get("last_operation") or {}
        if (current["state"] == "active"
                and last_operation.get("operation_id") == operation_id
                and last_operation.get("state") == "restored"):
            return _result(current, code="already_applied")
        item, disposition = _operation_item_in(journal, identity, generation, operation_id)
        if disposition == "terminal":
            raise LifecycleError("terminal")
        if item["state"] == "active" and item.get("last_operation", {}).get("operation_id") == operation_id:
            return _result(item, code="already_applied")
        if item["state"] not in {"quiescing", "draining", "drained", "unregister_failed", "unregistering"}:
            raise LifecycleError("operation_mismatch")
    try:
        if item["mode"] == "create":
            upgrade_pr.set_lifecycle_auto_merge(identity, generation, "active")
    except (OSError, ValueError):
        raise LifecycleError("partial_failure", status=5) from None
    with _journal_lock(root):
        journal = _load(root)
        item = _registration_in(journal, identity, generation)
        if item["state"] == "removed":
            raise LifecycleError("terminal")
        item["state"] = "active"
        item["auto_merge"] = "active" if item["mode"] == "create" else "not_applicable"
        item["last_operation"] = {"operation_id": operation_id, "state": "restored"}
        item["operation_id"] = None
        item["updated_at"] = _now()
        item.pop("last_error", None)
        _save(root, journal)
    return _result(item, code="ok", pending_candidates=_pending_candidate_count(root, identity["repository"]))


def _registration_in(journal, identity, generation):
    bucket = journal["registrations"].get(_identity_key(identity))
    item = bucket.get("generations", {}).get(str(generation)) if isinstance(bucket, dict) else None
    if not isinstance(item, dict):
        raise LifecycleError("stale_generation")
    if item.get("identity") != identity or item.get("registration_generation") != generation:
        raise LifecycleError("identity_mismatch")
    return item


def _operation_item_in(journal, identity, generation, operation_id):
    if not OPERATION_ID.fullmatch(str(operation_id)):
        raise LifecycleError("invalid_payload", status=2)
    item = _registration_in(journal, identity, generation)
    if item["state"] == "removed":
        if item.get("last_operation", {}).get("operation_id") == operation_id:
            return item, "terminal"
        raise LifecycleError("terminal")
    last_operation = item.get("last_operation") or {}
    if (last_operation.get("operation_id") == operation_id
            and last_operation.get("state") == "restored"):
        raise LifecycleError("operation_cancelled")
    if item.get("operation_id") is None:
        if item["state"] != "active":
            raise LifecycleError("operation_mismatch")
        item["operation_id"] = operation_id
    elif item["operation_id"] != operation_id:
        raise LifecycleError("operation_mismatch")
    return item, "current"


def _try_action_lock(root, identity):
    try:
        stream = _safe_lock(root, _action_lock_name(identity), nonblocking=True)
        stream.close()
        return False
    except BlockingIOError:
        return True


def active_registrations(root, *, exclude_repositories=()):
    excluded = {repo.lower() for repo in exclude_repositories}
    runtime_provider, runtime_base = upgrade_pr.forge_settings()
    current_forge = (runtime_provider, canonical_api_base(runtime_base))
    journal = _load(root)
    output = []
    for bucket in journal["registrations"].values():
        if not isinstance(bucket, dict):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        identity = bucket.get("identity")
        generations = bucket.get("generations")
        if not isinstance(identity, dict) or not isinstance(generations, dict):
            raise LifecycleError("unsafe_scheduler_state", status=5)
        try:
            validated = identity_from_document(identity)
        except LifecycleError:
            continue
        if validated != identity:
            raise LifecycleError("unsafe_scheduler_state", status=5)
        if (identity["provider"], identity["forge_instance"]) != current_forge:
            continue
        latest = generations.get(str(bucket.get("last_generation")))
        if (isinstance(latest, dict) and latest.get("state") == "active"
                and identity["repository"] not in excluded):
            output.append(latest)
    return sorted(output, key=lambda row: (row["identity"]["repository"], row["identity"]["environment"]))


def has_repository(root, repository):
    repository = repository.lower()
    journal = _load(root)
    for bucket in journal["registrations"].values():
        generations = bucket.get("generations", {}) if isinstance(bucket, dict) else {}
        if not isinstance(bucket, dict) or bucket.get("identity", {}).get("repository") != repository:
            continue
        latest = generations.get(str(bucket.get("last_generation")))
        if isinstance(latest, dict) and latest.get("state") != "removed":
            return True
    return False
